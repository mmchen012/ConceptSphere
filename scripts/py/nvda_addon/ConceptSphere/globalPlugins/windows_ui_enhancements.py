# Context menu fix: 2026.10.15 native menu speech ownership and tray helpers.
# windows_ui_enhancements.py - NVDA global plugin
#
# Deterministic window-focus build. Alt+Tab plus ordinary top-level foreground
# changes (new windows/apps and windows revealed after close) use one consistent
# title -> focus speech pattern. MiniTray hide/restore remains explicitly isolated.
# Provider-specific focus ranking is delegated to appModules when they opt in;
# the global plugin owns only foreground/transaction timing and speech ownership.
# Diagnostic raw Alt+Tab/Alt+F4 tracing remains available.
# MiniTray's injected vkE8 menu mask bypasses NVDA input handling during its
# bounded restore handoff; raw key diagnostics confirm the injection flag.
# Start-menu cleanup and duplicate desktop-icon churn suppression
# remain narrowly scoped. Non-focus quiet-window/menu/status behavior remains.
#
# WHAT IS IN HERE
#
#   1. QUIET WINDOWS (was minitrayQuiet)
#      An app "speaks" a sentinel through the controller client:
#          \x01MTQUIET:900\x01   open a 900 ms quiet window
#          \x01MTQUIET:0\x01     close it now
#          \x01MTQUIETSAFE:ms\x01 open/close quiet and cancel only when no
#                                  protected MiniTray result is in progress
#          \x01MTFINAL:text\x01 queue this protected result while staying quiet
#          \x01MTMENU:tail:text\x01
#                                  cancel competing speech inside NVDA, speak
#                                  the selected first-row label,
#                                  suppress redundant dialog/list scaffolding,
#                                  and then immediately speak the popup's already-
#                                  focused first item when the label completes
#          \x01MTNAV\x01         consume MiniTray popup navigation transport
#                                  before AHK changes the selection; the packet
#                                  itself is never spoken
#          \x01MTCLOSEMENU:hwnd:text\x01
#                                  speak the close result without changing focus
#          \x01MTCLOSETRAY:hwnd:remove:text\x01
#                                  speak the close result; optionally ask AHK to
#                                  remove its tray icon without focus navigation
#          \x01MTHIDEFINAL:tail:text\x01
#                                  defer desktop / hide-all results until
#                                  focus chatter has settled
#          \x01MTHIDEFOCUS:tail:hwnd:pid:text\x01
#                                  single-window hide: speak the hidden app +
#                                  newly exposed title, then that window's focus
#          \x01MTFINALFOCUS:hwnd:token:text\x01
#                                  speak text, then tell MiniTray to activate the
#                                  window and restore focus
#          \x01MTSAVEFOCUS:hwnd:pid\x01
#                                  remember NVDA's current focused object before hide
#          \x01MTRESTORESAVEDFOCUS:hwnd:pid\x01
#                                  recover terminal monitoring or announce the focused
#                                  control in other restored applications
#          \x01MTNATIVERESTORE:hwnd:pid[:spokenPrefix]\x01
#                                  release all MiniTray speech ownership and let the
#                                  next real foreground/focus transition run natively
#      Everything else is dropped for the duration, before it is synthesised.
#      Used by MiniTray and by ConsoleSelectAll. The sentinel is never spoken,
#      and without this plugin the strings are harmless.
#
#      WHY NOT cancelSpeech: cancelling can only INTERRUPT. NVDA queues an
#      announcement the moment focus or a selection changes, and with a synth
#      that renders on a background thread (SAPI5 mixers, dual-voice add-ons)
#      the audio is already on its way out before the next cancel lands. The
#      result is a clipped fragment of every announcement rather than silence.
#
#   2. DESKTOP CHURN (narrow duplicate focus + non-focus events)
#      Silences automatic Explorer desktop refresh events. Windows/OneDrive
#      can recreate the focused desktop LISTITEM and emit repeated gainFocus
#      plus selection events every few seconds. Event-only suppression was not
#      enough: the log showed the icon name had already reached speech before
#      event_selection ran. This version therefore uses two narrow guards:
#        - event guard: drops duplicate gainFocus for the same desktop icon;
#        - speech guard: drops a repeated name-only utterance for the currently
#          focused desktop icon unless a new user gesture or icon change occurs.
#      Arrowing to another icon remains spoken normally. Ctrl+Space explicitly
#      reports only "selected" or "not selected" after the state changes.
#
# INSTALL
#   1. NVDA -> Preferences -> Settings -> Advanced
#      Tick "Enable loading custom code from Developer Scratchpad Directory".
#   2. NVDA -> Tools -> Open developer scratchpad directory
#   3. Save as:  globalPlugins\windows_ui_enhancements.py
#      and delete the four files listed at the top.
#   4. Reload with NVDA+Ctrl+F3, or restart NVDA.
#
# GESTURES
#   Quiet-window status remains available in Input Gestures, unassigned.
#
# SAFETY
#   External quiet-window requests are capped at MAX_QUIET_MS. Protected
#   MiniTray results may extend suppression only while their bounded queue is
#   active, preventing focus chatter from interrupting queued status speech.

import ctypes
from ctypes import wintypes
import json
import os
import re
import time

import api
import config
import core
import eventHandler
import textInfos
import treeInterceptorHandler
import globalPluginHandler
import globalVars
import inputCore
import speech
import winUser
import ui
import controlTypes
import gui
import wx
from NVDAObjects import NVDAObject
from logHandler import log
from scriptHandler import script
from speech.commands import BreakCommand, CallbackCommand
from speech import sayAll as speechSayAll

# ---------------------------------------------------------------- settings

# Hard ceiling on a quiet window, in milliseconds.
MAX_QUIET_MS = 1500

# One-shot bypass for NVDA's own post-Ctrl+NVDA+F3 confirmation. Global plugin
# reload temporarily reuses the startup focus guard, but that guard must not
# suppress the native reload result itself.
_allow_native_plugins_reloaded_until = 0.0

# Sentinel prefixes accepted. MTQUIET is what MiniTray and ConsoleSelectAll
# already send; CSQUIET is the neutral name for anything written later.
OPEN_PREFIXES = ("\x01MTQUIET:", "\x01CSQUIET:")
SAFE_QUIET_PREFIX = "\x01MTQUIETSAFE:"
FINAL_PREFIX = "\x01MTFINAL:"
MENU_PREFIX = "\x01MTMENU:"
POPUP_NAVIGATION_COMMAND = "\x01MTNAV\x01"
CLOSE_MENU_PREFIX = "\x01MTCLOSEMENU:"
CLOSE_TRAY_PREFIX = "\x01MTCLOSETRAY:"
HIDE_FINAL_PREFIX = "\x01MTHIDEFINAL:"
HIDE_FOCUS_PREFIX = "\x01MTHIDEFOCUS:"
MODE_GUARD_PREFIX = "\x01MTMODEGUARD:"
RESTORE_FINAL_PREFIX = "\x01MTRESTOREFINAL:"
FINAL_FOCUS_PREFIX = "\x01MTFINALFOCUS:"
REPORT_LINE_PREFIX = "\x01MTREPORTLINE:"
SAVE_FOCUS_PREFIX = "\x01MTSAVEFOCUS:"
RESTORE_SAVED_FOCUS_PREFIX = "\x01MTRESTORESAVEDFOCUS:"
NATIVE_RESTORE_PREFIX = "\x01MTNATIVERESTORE:"
NATIVE_RESTORE_HANDOFF_MS = 1500
# Must match MiniTray's A_MenuMaskKey := "vkE8". No other injected key or
# physical key is exempt from normal NVDA input/speech cancellation.
MINITRAY_MENU_MASK_VK = 0xE8
DETERMINISTIC_RESTORE_FOCUS_GAP_MS = 80
DETERMINISTIC_RESTORE_REPLAY_MS = 180
DETERMINISTIC_RESTORE_SECOND_REPLAY_MS = 480
DETERMINISTIC_RESTORE_THIRD_REPLAY_MS = 820
DETERMINISTIC_RESTORE_HARD_MS = 1200
# MiniTray restore gestures can still have Ctrl physically held when the restored
# foreground starts speaking.  Poll until that *triggering* Ctrl is released so
# it cannot immediately cancel the title it just caused us to announce.
MINITRAY_TRIGGER_CTRL_RELEASE_POLL_MS = 10
DETERMINISTIC_RESTORE_STABLE_MS = 80
DETERMINISTIC_RESTORE_POST_SAFETY_MS = 500

# Alt+Tab deterministic transaction. Alt release never cancels the title or
# row/column phase. A new Tab while Alt remains held is the only normal
# supersede path, because that explicitly selects a different window.
ALT_TAB_POLL_MS = 12
ALT_TAB_FOCUS_GAP_MS = 0
ALT_TAB_RELEASE_FOCUS_PROBE_MS = 8
ALT_TAB_RELEASE_FOCUS_PROBE_MAX_ATTEMPTS = 15
ALT_TAB_FOCUS_CAPTURE_HARD_MS = 4500
ALT_TAB_APPMODULE_FOCUS_SETTLE_MS = 90
ALT_TAB_TITLE_MIN_MS = 350
ALT_TAB_SEGMENT_MAX_MS = 4200
ALT_TAB_WORD_MS = 180
ALT_TAB_CHAR_MS = 24
ALT_TAB_PUNCT_MS = 55
ALT_TAB_SEGMENT_TAIL_MS = 160
# Phase transitions use a tighter estimate than the post-speech safety guard.
# The old transition path inherited ALT_TAB_SEGMENT_TAIL_MS (160 ms), which
# became audible silence before row/column and was then followed by the explicit
# 80 ms focus gap. Keep the conservative estimator for duplicate-speech guards,
# but do not bake that safety tail into audible phase timing.
ALT_TAB_TRANSITION_MIN_MS = 220
ALT_TAB_TRANSITION_WORD_MS = 160
ALT_TAB_TRANSITION_CHAR_MS = 20
ALT_TAB_TRANSITION_PUNCT_MS = 40
ALT_TAB_FOCUS_POST_SAFETY_MS = 300
ALT_TAB_NATIVE_FOCUS_IDLE_MS = 500
ALT_TAB_PRE_RELEASE_FOCUS_FALLBACK_MS = 90
ALT_TAB_CHROMIUM_STRUCTURAL_HOLD_MS = 90
# Chromium can expose a different amount of document/landmark context depending
# on whether its virtual buffer is being created or merely reused.  Debounce
# native focus fragments very briefly, then emit one normalized presentation
# without walking the accessibility tree.
ALT_TAB_CHROMIUM_NORMALIZE_SETTLE_MS = 55
# Explorer may announce its Items View container a few milliseconds before its
# appModule redirects focus to the real list item. Hold only that container
# briefly; if the leaf arrives, deliver the combined hierarchy immediately.
ALT_TAB_EXPLORER_CONTEXT_HOLD_MS = 110

# NVDA Log Viewer close/return recovery.  Escape and Alt+F4 are consumed while
# NVDA's wx Log Viewer owns logical focus, because Windows can already report
# the underlying application as foreground while NVDA focus remains inside the
# viewer.  Close the actual wx frame first, verify that it is gone/hidden, then
# explicitly reactivate and synchronize the remembered genuine application.
NVDA_LOG_VIEWER_CLOSE_RESTORE_RETRY_MS = 25
NVDA_LOG_VIEWER_CLOSE_RESTORE_MAX_ATTEMPTS = 20
NVDA_LOG_VIEWER_CLOSE_RESTORE_SYNC_MS = 45
NVDA_LOG_VIEWER_CLOSE_FORCE_AFTER_ATTEMPT = 8
# Never replay a Chromium virtual-buffer page dump as focus speech.  Generic
# containers instead use the nearest short native browse descendant NVDA emits.
CHROMIUM_NATIVE_DESCENDANT_MAX_TOKENS = 32
CHROMIUM_NATIVE_DESCENDANT_MAX_CHARS = 480
NATIVE_FOCUS_REPEAT_SUPPRESS_MS = 120
# Diagnostic observation window after Alt+F4.
ALT_F4_DIAGNOSTIC_MS = 3000

# Chromium can briefly promote an orphaned Chrome_WidgetWin_1 after Alt+F4.
# Guard only the narrow close path where the source itself is Chromium.  A
# resulting Chromium foreground is accepted as soon as it exposes a meaningful
# focused descendant.  If it remains structurally focusless, recover only to a
# top-level application window that was already visible before Alt+F4; otherwise
# fall back to the Explorer Desktop.  This deliberately does not key on titles.
ALT_F4_ORPHAN_INITIAL_DELAY_MS = 120
ALT_F4_ORPHAN_RETRY_MS = 60
ALT_F4_ORPHAN_SETTLE_MS = 650
ALT_F4_ORPHAN_HARD_MS = 4000
ALT_F4_ORPHAN_RECOVERY_RETRY_MS = 70
ALT_F4_ORPHAN_RECOVERY_MAX_ATTEMPTS = 5
ALT_F4_ORPHAN_APPS = {"msedge", "chrome"}
ALT_F4_ORPHAN_CLASSES = {"chrome_widgetwin_1"}

ALT_TAB_SWITCHER_CLASSES = {"xamlexplorerhostislandwindow", "multitaskingviewframe", "taskswitcherwnd"}

# Ordinary foreground transitions (new window/app, taskbar activation, or a
# window revealed after the foreground window closes) use the same audible
# title -> fixed gap -> focus pattern as Alt+Tab. This state is deliberately
# independent of MiniTray and the task switcher.
WINDOW_FOCUS_GAP_MS = 80
WINDOW_FOCUS_CAPTURE_HARD_MS = 1800
WINDOW_FOCUS_TITLE_RETRY_MS = 50
WINDOW_FOCUS_TITLE_MAX_ATTEMPTS = 12
WINDOW_FOCUS_CANDIDATE_STABLE_MS = 40
# Shared focus-hierarchy settling. Native foreground transitions often arrive in
# two pieces only a few milliseconds apart: a structural context followed by
# its focused leaf (for example list -> item or document -> control). Do not
# commit the first container before the leaf has had a bounded chance to arrive.
FOCUS_HIERARCHY_RETRY_MS = 20
FOCUS_HIERARCHY_LEAF_STABLE_MS = 45
FOCUS_HIERARCHY_CONTEXT_ONLY_MS = 160
# A document that still reports BUSY is not a stable focus destination. Chromium
# can expose the document several hundred milliseconds before its real focused
# descendant becomes available. Give that provisional context a longer bounded
# settle window so we do not commit "document, busy" and then suppress the
# actual edit/button focus as late native speech.
FOCUS_HIERARCHY_BUSY_CONTEXT_ONLY_MS = 900
# When keyboard focus remains on a document, NVDA browse mode can still emit a
# useful native descendant presentation for the virtual-caret item (for example
# ``clickable, same page, link, Skip to content``).  Preserve that *entire*
# short native descendant sequence as a bounded fallback rather than reducing
# the result to ``document``.  Large buffer/Say-All bursts are intentionally
# excluded so this can never turn an Alt+Tab focus announcement into page readout.
FOCUS_HIERARCHY_NATIVE_TREE_STABLE_MS = 120
FOCUS_HIERARCHY_NATIVE_TREE_MAX_ITEMS = 24
FOCUS_HIERARCHY_NATIVE_TREE_MAX_CHARS = 600
# Alt+Tab resolves the complete bounded focus ancestry internally, but speaks
# only the final accessibility-object levels: normally the immediate parent /
# container plus the focused leaf.  Count object levels, not speech tokens, so
# a leaf such as ``Download file, button`` remains one intact level.
ALT_TAB_FOCUS_SPOKEN_LEVELS = 2
ALT_TAB_FULL_DESCENDANT_TREE_PROBE_MS = 20
ALT_TAB_FULL_DESCENDANT_TREE_WAIT_MS = 520
# When a reactivated window initially reports only a structural container, give
# the provider a short chance to restore its own child focus. If it remains on
# the container, retry the last genuine focused descendant for that *same*
# top-level HWND/PID/title. This is application-independent and never searches
# for or invents a control.
FOCUS_DESCENDANT_RESTORE_DELAY_MS = 110
FOCUS_DESCENDANT_RESTORE_RETRY_MS = 35
FOCUS_DESCENDANT_RESTORE_MAX_ATTEMPTS = 4
WINDOW_FOCUS_POST_SAFETY_MS = 300
# A console may first expose only ``terminal, blank`` and then publish the real
# PowerShell prompt a few dozen milliseconds later. Hold that placeholder only
# for terminals so the prompt can replace it before the deterministic focus
# utterance commits.
WINDOW_FOCUS_TERMINAL_BLANK_HOLD_MS = 160
WINDOW_FOCUS_TERMINAL_OUTPUT_FIX_BUILD = "0.1.0"
WINDOW_FOCUS_EXCLUDED_CLASSES = {
    "progman",
    "workerw",
    "shell_traywnd",
    "notifyiconoverflowwindow",
    "foregroundstaging",
}

# Shell/input helper processes are not user application windows and must not
# become startup restore targets.
STARTUP_FOCUS_EXCLUDED_APPS = {
    # Windows shell surfaces which may briefly own foreground during
    # NVDA/Explorer teardown but are not genuine application windows to restore.
    "searchhost",
    "startmenuexperiencehost",
    "shellexperiencehost",
    "textinputhost",
}

# NVDA restart/reload focus restoration. Windows can move keyboard focus to the
# notification area while NVDA is shutting down, so remember the last genuine
# foreground application window and reclaim it after the new NVDA instance has
# finished initializing.
# Start as soon as NVDA's wx loop is available. Focus activation is retried
# below, so a long unconditional startup settle is unnecessary.
STARTUP_FOCUS_RESTORE_DELAY_MS = 120
STARTUP_FOCUS_VERIFY_MS = 90
STARTUP_FOCUS_RETRY_MS = 120
STARTUP_FOCUS_MAX_ATTEMPTS = 8
# Suppress transient notification-area focus and browser page-load chatter only
# for the bounded restore window. This is a safety ceiling, not a settle delay;
# keep it close to the maximum retry span so a blocked provider cannot leave
# ordinary speech muted for five seconds.
STARTUP_SPEECH_GUARD_MAX_MS = 1800
STARTUP_SPEECH_POST_SAFETY_MS = 450

# Deterministic foreground transitions must not let a newly constructed virtual
# buffer start NVDA's automatic page-load Say All.  The guard is armed before
# Alt+Tab is dispatched, or before an ordinary foreground event is handed to
# NVDA's native handler, and is held until the deterministic focus transaction
# ends.  A short poll also stops a Say All that races the config change.
FOCUS_TRANSITION_SAYALL_POLL_MS = 35

# NVDA tears global plugins down before it removes its own tray icon.  Keep our
# speech hook alive across that final GUI teardown so notification-area focus
# churn cannot be spoken after the add-on instance itself has terminated.
NVDA_EXIT_SPEECH_GUARD_MAX_MS = 10000

# A modal action can destroy one dialog, briefly expose its owner/previous
# window, and then create a second top-level dialog.  Keep that tiny handoff
# quiet and reclaim the newly created modal instead of announcing the transient
# owner window.
MODAL_FOLLOWUP_RETRY_MS = 40
MODAL_FOLLOWUP_MAX_ATTEMPTS = 60
MODAL_FOLLOWUP_CLAIM_DELAY_MS = 35
# Same-HWND wizard/property-page transitions need a short content-settle window.
# During this interval the modal handoff guard owns speech, then either announces
# the changed page content or replays the newly focused control if the page did
# not actually change.
MODAL_SAME_WINDOW_PAGE_STABLE_MS = 80
MODAL_SAME_WINDOW_FOCUS_FALLBACK_MS = 280
MODAL_PAGE_CONTENT_MAX_ITEMS = 12
MODAL_PAGE_CONTENT_MAX_CHARS = 1800
# Real dialogs belong to NVDA, not to this plugin's deterministic window-focus
# machinery.  Keep the legacy dialog helpers below for compatibility/review, but
# do not arm them while this policy is enabled.  This deliberately covers native
# #32770 dialogs as well as top-level windows NVDA exposes with Role.DIALOG.
NATIVE_NVDA_DIALOG_HANDLING = True
WINDOW_FOCUS_DIALOG_SINGLE_OWNER = False

# When an activated dialog disappears and focus returns to a normal window,
# keep only a tiny grace period for a genuine same-process follow-up dialog.
# Example: Registry Editor briefly returns Explorer before showing its success
# dialog (~177 ms in the observed trace). The final success dialog, however,
# exits regedit entirely, so that case can release immediately.
MODAL_RETURN_STABILIZE_MS = 250

# Dialog foreground, focus and speech are handled by Windows and NVDA.
NATIVE_DIALOG_FIX_VERSION = "3.1.4"
_last_native_dialog_root = 0

# NVDA Find (NVDA+Ctrl+F) is not an application-focus operation.  Closing the
# NVDA Find dialog moves NVDA's virtual/review caret inside the source document,
# while the operating-system focus can legitimately remain on an unrelated
# descendant (for example an edit field).  Capture NVDA's own post-Find speech
# for a short stable window and replay that result without requiring it to match
# the OS focus object.  This is keyed only to the NVDA Find gesture/dialog
# lifecycle, so it is independent of browser/application identity.
NVDA_FIND_OPEN_TIMEOUT_MS = 2500
NVDA_FIND_RETURN_TIMEOUT_MS = 1800
NVDA_FIND_RESULT_RETRY_MS = 25
NVDA_FIND_RESULT_MIN_CAPTURE_MS = 120
NVDA_FIND_RESULT_STABLE_MS = 70
NVDA_FIND_RESULT_HARD_MS = 700
NVDA_FIND_RESULT_POST_SAFETY_MS = 250

RESTORE_FOCUS_MESSAGE = 0x8154
TRAY_ICON_HIDE_MESSAGE = 0x8155
REPORT_LINE_RETRY_MS = 100
REPORT_LINE_MAX_ATTEMPTS = 20

SAVED_FOCUS_RETRY_MS = 80
SAVED_FOCUS_MAX_ATTEMPTS = 15
SAVED_FOCUS_QUIET_MS = 350
SAVED_FOCUS_CACHE_LIMIT = 64
MENU_ANNOUNCE_DELAY_MS = 80
HIDE_FINAL_ANNOUNCE_DELAY_MS = 120
HIDE_FOCUS_PREPARE_DELAY_MS = 0
RESTORE_FINAL_PREPARE_DELAY_MS = 40
RESTORE_FINAL_ANNOUNCE_DELAY_MS = 120
RESTORE_TITLE_MIN_MS = 650
RESTORE_TITLE_MAX_MS = 3200
RESTORE_FOCUS_MIN_MS = 650
RESTORE_FOCUS_MAX_MS = 4500
RESTORE_FINAL_MAX_ATTEMPTS = 6

# MiniTray restore is an explicit foreground transaction. The restore path
# uses one short fixed provider-settle budget and then freezes the best focus
# already exposed by OS/NVDA events; it never performs a descendant tree scan.
RESTORE_TRANSACTION_POLL_MS = 45
RESTORE_TRANSACTION_STABLE_SAMPLES = 2
RESTORE_TRANSACTION_TIMEOUT_MS = 700
RESTORE_TRANSACTION_SPEECH_LOG_LIMIT = 20

# Restore focus is control-driven rather than application-driven.  The
# provider gets a short initial settle budget. If the only thing exposed at
# that point is an unusable frame/UNKNOWN proxy, keep listening briefly for a
# *meaningful* focus object, but never change the audible title -> focus pause.
# Title and focus are still ONE NVDA speech sequence; BreakCommand is the only
# intentional audible gap.
RESTORE_FOCUS_CAPTURE_SETTLE_MS = 150
HIDE_FOCUS_CAPTURE_SETTLE_MS = 40
RESTORE_FOCUS_CAPTURE_HARD_MS = 360
RESTORE_FOCUS_CAPTURE_RETRY_MS = 25
RESTORE_TITLE_FOCUS_GAP_MS = 80
RESTORE_FOCUS_TREE_MAX_NODES = 450  # legacy helper limit; restore path no longer scans
RESTORE_FOCUS_CACHE_LIMIT = 128
RESTORE_FOCUS_CACHE_FILENAME = "conceptSphereQuiet-focus-cache.json"
RESTORE_FOCUS_CACHE_WRITE_DELAY_MS = 1200

# Browser virtual buffers are frequently rebuilt when MiniTray restores a
# hidden Edge/Firefox/Chrome window. During that rebuild NVDA normally performs
# two actions that are useful for a genuine page load but harmful for a window
# restore: automatic Say All and automatic browse/focus-mode switching. Hold
# both behaviors off only while an explicit browser restore transaction owns
# the foreground.
BROWSER_RESTORE_APPS = {"msedge", "firefox", "chrome", "ms-teams"}
BROWSER_RESTORE_VB_KEYS = (
    "autoSayAllOnPageLoad",
    "autoPassThroughOnFocusChange",
    "autoPassThroughOnCaretMove",
)
MINITRAY_MODE_GUARD_VB_KEYS = (
    "autoSayAllOnPageLoad",
    "autoPassThroughOnFocusChange",
    "autoPassThroughOnCaretMove",
)

# Protected MiniTray speech is serialized without CallbackCommand. The user's
# dual-voice synthesizer does not reliably execute callbacks, so queue progress
# uses a conservative duration estimate instead. The estimate only controls
# when the next MiniTray result may start; ordinary user input can still cancel
# NVDA speech in the normal way.
MINITRAY_QUEUE_GAP_MS = 100
MINITRAY_QUEUE_MIN_SPEECH_MS = 1800
MINITRAY_QUEUE_MAX_SPEECH_MS = 9000
MINITRAY_QUEUE_WORD_MS = 220
MINITRAY_QUEUE_CHAR_MS = 32
MINITRAY_QUEUE_PUNCT_MS = 90
MINITRAY_QUEUE_LIMIT = 32

CLOSE_CHAR = "\x01"

# Classic desktop icon view: SysListView32 below Progman or WorkerW.
_DESKTOP_TOP_CLASSES = ("Progman", "WorkerW")

# Set True only while diagnosing desktop events. Suppressed-event messages are
# debug-level by default so startup reconciliation cannot flood the NVDA log.
DEBUG_DESKTOP_CHURN = False

# Ctrl+Space toggles and plain Space selections are reported explicitly after
# Explorer has updated the focused desktop item's state. Native desktop
# selection events remain suppressed because refreshes emit the same events.
DESKTOP_SELECTION_REPORT_RETRY_MS = 40
DESKTOP_SELECTION_REPORT_MAX_ATTEMPTS = 5

try:
    from controlTypes import Role
    LIST_ROLE = Role.LIST
    LISTITEM_ROLE = Role.LIST_ITEM if hasattr(Role, "LIST_ITEM") else Role.LISTITEM
except Exception:  # older NVDA
    LIST_ROLE = controlTypes.ROLE_LIST
    LISTITEM_ROLE = controlTypes.ROLE_LISTITEM

# Windows 11 Start-menu cleanup. These overlays do not move focus; they only
# remove redundant ancestor speech from Start's own accessibility containers.
HOST_APPS = ("searchhost", "startmenuexperiencehost")

def _roleSet(*names):
    out = set()
    enum = getattr(controlTypes, "Role", None)
    if enum is None:
        return out
    for name in names:
        role = getattr(enum, name, None)
        if role is not None:
            out.add(role)
    return out

LEAF_ROLES = _roleSet(
    "LISTITEM", "LIST_ITEM", "MENUITEM", "MENU_ITEM", "BUTTON", "STATICTEXT",
    "STATIC_TEXT", "EDITABLETEXT", "EDIT", "LINK", "GRAPHIC", "IMAGE",
    "CHECKBOX", "CHECK_BOX", "RADIOBUTTON", "RADIO_BUTTON", "TREEVIEWITEM",
    "TREE_VIEW_ITEM", "TAB", "SEPARATOR", "TOGGLEBUTTON",
)

try:
    from NVDAObjects.UIA import UIA
except Exception:
    UIA = None

# ---------------------------------------------------------------- 1. quiet

_quiet_until = 0.0          # time.monotonic() value; 0 = not quiet
# MiniTray final icon removal can leave a stale Windows 11 XAML
# SystemTrayIcon focused even after the restored application owns the
# foreground.  Reject only notification-area focus for a bounded period;
# real user input releases the quarantine immediately.
MINITRAY_TRAY_FOCUS_POST_GUARD_MS = 1500
_minitray_tray_focus_post_until = 0.0
_minitray_tray_focus_post_target_hwnd = 0
_menu_announcement_serial = 0
_hide_announcement_serial = 0
_restore_final_announcement_serial = 0
_orig_speak = None
_orig_cancel_speech = None
_minitray_menu_mask_hook_state = None
_minitray_menu_mask_context = None
_physical_alt_interrupt_until = 0.0

# Protected MiniTray announcements. A new hide/restore command is appended here
# instead of cancelling the sentence already being spoken.
_minitray_announcement_queue = []
_minitray_announcement_active = False
_minitray_announcement_scheduled = False
_minitray_announcement_generation = 0
_minitray_current_announcement = None
_minitray_prioritize_next_hide = False

_restore_transaction_serial = 0
_restore_transactions = {}
_browser_restore_guard_tokens = {}
_browser_restore_saved_vb_config = {}
_browser_restore_vb_refcounts = {}
_last_terminal_focus_speech_key = None
_last_terminal_focus_speech_at = 0.0
_minitray_quiet_terminal_focus_by_window = {}

# The off-screen AutoHotkey focus bridge is an implementation detail. This
# independent guard prevents its dialog/edit/blank ancestry from leaking even
# during a temporary MiniTray/plugin version mismatch.
_minitray_bridge_chatter_until = 0.0

# Bounded one-shot guard armed by MTMENU. MiniTray exposes its popup as a real
# dialog containing a ListBox, so native NVDA normally says both 'MiniTray,
# dialog' and 'MiniTray menu, list' before the focused item. During this short
# menu-open window those two structural packets are suppressed, while the
# focused list item and all subsequent navigation remain native.
_minitray_compact_menu_until = 0.0
# MTMENU carries the already-selected first row. The plugin speaks that row once
# and suppresses the popup's native dialog/list/item-state duplicates until the
# protected first-item utterance completes.
_minitray_menu_waiting_for_navigation = False
_minitray_menu_initial_speech_pending = None
_minitray_menu_direct_item_spoken = False

# A rejected background focus event must not be allowed to retarget NVDA's
# logical focus or emit a trailing caret/name packet while another application
# still owns the real Win32 foreground. The guard is short and is cleared as
# soon as the foreground focus cache is repaired.
_background_focus_repair_generation = 0
_background_focus_guard_until = 0.0
_background_focus_rejected_root = 0
_background_focus_expected_foreground = 0
_background_focus_repair_state = None
_background_focus_watch_generation = 0
_background_focus_watch_active = False
_foreground_event_dispatch_depth = 0
_foreground_event_dispatch_target = (0, 0)
_foreground_cache_repair_state = None
_foreground_cache_repair_busy = False


def _synchronize_nvda_foreground_cache(source):
    """Repair a stale foreground independently of the focused control.

    A handoff may already have installed the right focused child, so another
    native gainFocus need not rebuild NVDA's foreground object. Resolve only
    the real foreground window, never a control's provider ancestry. Call on
    the main thread after event dispatch or from the existing focus watch.
    """
    global _foreground_cache_repair_state, _foreground_cache_repair_busy
    if (not _background_focus_watch_active or _foreground_cache_repair_busy
            or _foreground_event_dispatch_depth):
        return False
    _foreground_cache_repair_busy = True
    try:
        target = int(winUser.getForegroundWindow() or 0)
        if _foreground_application_owns_focus_speech(target):
            _foreground_cache_repair_state = None
            return False
        if not target or _alt_tab_is_switcher_hwnd(target):
            _foreground_cache_repair_state = None
            return False
        cached = api.getForegroundObject()
        cached_root = int(_root_window_handle(cached) or 0)
        if cached_root == target and not _object_has_destroyed_window(cached):
            _foreground_cache_repair_state = None
            return True

        # Wait for a real focused control in this window. A task-switcher
        # selection or an owned popup is not proof of the target's focus.
        focus = api.getFocusObject()
        if (_object_has_destroyed_window(focus)
                or int(_root_window_handle(focus) or 0) != target):
            return False
        pid = int(_window_process_id(target) or 0)
        if not pid:
            return False
        generation = _background_focus_watch_generation
        now = time.monotonic()
        state = _foreground_cache_repair_state
        if (state is None or state["target"] != target or state["pid"] != pid
                or state["cached"] is not cached):
            state = _foreground_cache_repair_state = {
                "target": target, "pid": pid, "cached": cached,
                "attempts": 0, "retry_after": 0.0,
            }
        # Do not turn a broken provider into a new query on every tree event
        # or watch tick. A different foreground/cache starts a fresh budget.
        if state["attempts"] >= 3 or now < state["retry_after"]:
            return False
        state["attempts"] += 1
        state["retry_after"] = now + 0.5

        desktop = api.getDesktopObject()
        candidate = desktop.objectInForeground() if desktop is not None else None
        if (candidate is None or _object_has_destroyed_window(candidate)
                or int(_root_window_handle(candidate) or 0) != target):
            return False
        # Provider calls can yield to another activation, native cache update,
        # or plugin reload. Never commit a result belonging to an old target.
        focus = api.getFocusObject()
        if (not _background_focus_watch_active
                or generation != _background_focus_watch_generation
                or api.getForegroundObject() is not cached
                or _object_has_destroyed_window(focus)
                or int(_root_window_handle(focus) or 0) != target
                or int(winUser.getForegroundWindow() or 0) != target
                or int(_window_process_id(target) or 0) != pid):
            return False
        if api.setForegroundObject(candidate) is False:
            return False
        _foreground_cache_repair_state = None
        log.info(
            "NVDA foreground cache synchronized: hwnd=%s pid=%s "
            "previousRoot=%s source=%s", target, pid, cached_root, source,
        )
        return True
    except Exception:
        log.debugWarning("NVDA foreground cache recovery unavailable", exc_info=True)
        return False
    finally:
        _foreground_cache_repair_busy = False


def _object_has_destroyed_window(obj):
    """Check HWND lifetime before touching an accessibility provider.

    No HWND means unknown (for example a provider-only object), not destroyed.
    PID validation also catches an HWND recycled by a different process.
    """
    try:
        hwnd = int(getattr(obj, "windowHandle", 0) or 0)
        if not hwnd:
            return False
        is_window = ctypes.windll.user32.IsWindow
        is_window.argtypes = [wintypes.HWND]
        is_window.restype = wintypes.BOOL
        if not is_window(hwnd):
            return True
        native_pid = int(_window_process_id(hwnd) or 0)
        object_pid = int(getattr(obj, "processID", 0) or 0)
        return bool(native_pid and object_pid and native_pid != object_pid)
    except Exception:
        return False


def _clear_background_focus_repair():
    global _background_focus_guard_until, _background_focus_rejected_root
    global _background_focus_expected_foreground, _background_focus_repair_state
    _background_focus_guard_until = 0.0
    _background_focus_rejected_root = 0
    _background_focus_expected_foreground = 0
    _background_focus_repair_state = None


def _request_background_focus_repair(source="event"):
    """Coalesce recovery requests; never query a provider in a speech hook."""
    global _background_focus_repair_generation, _background_focus_repair_state
    global _background_focus_guard_until, _background_focus_rejected_root
    global _background_focus_expected_foreground
    if not _background_focus_watch_active:
        return False
    try:
        if _foreground_application_owns_focus_speech():
            _clear_background_focus_repair()
            return False
        focus = api.getFocusObject()
        reject, root, foreground = _background_focus_event_is_unowned(focus)
        if not reject or not foreground:
            return False
        pid = int(_window_process_id(foreground) or 0)
        if not pid or not ctypes.windll.user32.IsWindow(foreground):
            return False
        state = _background_focus_repair_state
        stamp = getPhysicalInputStamp()
        if (state is not None and state["focus"] is focus
                and state["foreground"] == foreground and state["pid"] == pid
                and state["input"] == stamp):
            # Neither background events nor speech may restart an exhausted
            # budget. New physical input or a genuinely different target is
            # required before another automatic recovery transaction.
            return True
        _background_focus_repair_generation += 1
        generation = _background_focus_repair_generation
        _background_focus_repair_state = {
            "generation": generation, "focus": focus,
            "foreground": foreground, "pid": pid, "attempts": 0,
            "deadline": time.monotonic() + 1.5, "source": source, "input": stamp,
        }
        _background_focus_guard_until = time.monotonic() + 1.5
        _background_focus_rejected_root = root
        _background_focus_expected_foreground = foreground
        core.callLater(0, _repair_nvda_focus_after_background_event,
                       generation, foreground, root)
        return True
    except Exception:
        log.debugWarning("Unable to schedule foreground focus recovery", exc_info=True)
        return False


def _watch_destroyed_focus(generation):
    """Cover destroyed focus and handoffs with no further native focus event."""
    if not _background_focus_watch_active or generation != _background_focus_watch_generation:
        return
    try:
        if _active_standard_dialog_hwnd() or _foreground_application_owns_focus_speech():
            _clear_background_focus_repair()
        elif _object_has_destroyed_window(api.getFocusObject()):
            _request_background_focus_repair("destroyed-window watch")
        else:
            _synchronize_nvda_foreground_cache("foreground watch")
    except Exception:
        log.debugWarning("Destroyed-window focus check failed", exc_info=True)
    finally:
        if _background_focus_watch_active and generation == _background_focus_watch_generation:
            core.callLater(200, _watch_destroyed_focus, generation)

# eventHandler.executeEvent performs NVDA's doPreGainFocus bookkeeping before
# global-plugin event_gainFocus handlers run.  Keep a pre-dispatch hook so an
# unowned background focus event can never temporarily replace NVDA's logical
# focus (or start/refresh terminal LiveText output) in the first place.
_orig_execute_event = None

# One-shot MiniTray -> application native handoff. MiniTray deliberately moves
# focus through its hidden bridge, releases the quiet gate, then activates the
# real target. This marker exists only for the explicit restore transaction.
_native_restore_target_hwnd = 0
_native_restore_target_pid = 0
_native_restore_until = 0.0
_native_restore_passthrough_hwnd = 0
_native_restore_passthrough_until = 0.0

# MiniTray deterministic restore capture. NVDA remains responsible for deciding
# what the focused control sounds like; this layer only buffers that already-
# generated native speech and releases one title + fixed-gap + focus sequence.
_deterministic_restore_generation = 0
_deterministic_restore_state = None

# Separate Alt+Tab transaction state. This intentionally does not share state
# with MiniTray; both use the same capture/freeze principle, but their input
# and lifecycle rules are different.
_alt_tab_generation = 0
_alt_tab_state = None
# In-memory context learned only from native Chromium focus speech.  Keyed by
# top-level HWND + current window title so a later Alt+Tab revisit can reuse the
# same document/landmark vocabulary even when Chromium omits it after its vbuf
# has already been initialized.
_alt_tab_chromium_context_cache = {}

# Generic ordinary-window activation transaction.
_window_focus_generation = 0
_window_focus_state = None
_last_observed_foreground_hwnd = 0
_last_real_foreground_hwnd = 0
_startup_focus_record = None
_startup_focus_restore_generation = 0
_startup_focus_restore_pending = False
_startup_speech_guard_generation = 0
_startup_speech_guard_until = 0.0
_startup_browser_guard_token = None
# Native Chromium fragments observed while the startup speech guard is active.
# These are fed into the same normalizer used by Alt+Tab so startup and later
# restores describe the same focus in the same way.
_startup_chromium_focus_fragments = []
_startup_chromium_target_hwnd = 0

# Manual/restart shutdown speech protection.  Once core.triggerNVDAExit
# commits to an exit/restart, cancel current speech and set NVDA's process-local
# speech mode to OFF before any GUI/tray teardown begins.
_nvda_exit_speech_guard_until = 0.0
_orig_nvda_trigger_exit = None
# During restart/exit, physically return foreground + keyboard focus to the last
# genuine application before NVDA's own notification-area icon is destroyed.
# The dying process is already muted, so these focus events remain silent.
_nvda_exit_focus_restore_target_hwnd = 0
_nvda_exit_focus_restore_count = 0

# Starting NVDA from its desktop/keyboard shortcut while another NVDA instance
# is running uses an external launcher process which posts WM_QUIT directly to
# the existing NVDA wx window. That bypasses ExitDialog and reaches
# core.triggerNVDAExit only after wx.MainLoop has already returned. A
# thread-local WH_GETMESSAGE hook lets us see WM_QUIT at dequeue time and mute
# speech before wx processes it.
_nvda_wm_quit_hook_handle = None
_nvda_wm_quit_hook_proc = None

# External relaunch detection for:
#   nvda_slave.exe launchNVDA -r ...
# The launcher/new NVDA process can cause Explorer notification-area focus churn
# before the old NVDA instance dequeues WM_QUIT. Detect PIDs that appear after
# this plugin instance's startup baseline; the replacement instance therefore
# cannot mistake the old/launcher processes for its own shutdown signal.
_NVDA_RELAUNCH_PROCESS_CACHE_UNTIL = 0.0
_NVDA_RELAUNCH_PROCESS_CACHE_VALUE = False
NVDA_RELAUNCH_PROCESS_CACHE_MS = 35

# Per-process relaunch baseline.  The old NVDA plugin instance was initialized
# long before a restart, so nvda_slave/new NVDA PIDs that appear later are new
# evidence.  The replacement NVDA initializes while those launcher/old-instance
# PIDs already exist, so it records them as baseline and must not mute itself.
_NVDA_RELAUNCH_BASELINE_PIDS = set()
_NVDA_RELAUNCH_BASELINE_READY = False
_NVDA_RELAUNCH_STARTUP_GRACE_UNTIL = 0.0
NVDA_RELAUNCH_STARTUP_GRACE_MS = 4000

# Short-lived generic nested-modal watcher.  It is armed only when an
# activation key is pressed while a standard top-level dialog owns foreground.
_modal_followup_generation = 0
_modal_followup_state = None

# Short-lived NVDA Find handoff.  This tracks the NVDA-owned Find dialog and
# the source/return top-level window, never a product/process name.
_nvda_find_generation = 0
_nvda_find_state = None

# Narrow NVDA Log Viewer close/return handoff.  This is deliberately separate
# from ordinary modal/Alt+Tab state because the viewer lives in NVDA's own
# process and can retain NVDA logical focus even after Windows foreground has
# already moved to the underlying application.
_nvda_log_viewer_close_generation = 0
_nvda_log_viewer_close_state = None

# Alt+F4 diagnostics plus a narrow Chromium orphan-foreground guard.
_alt_f4_diag_serial = 0
_alt_f4_diag_until = 0.0
_alt_f4_orphan_generation = 0
_alt_f4_orphan_state = None

_saved_focus_objects = {}
_recovered_terminal_objects = {}
_recovered_generic_focus_objects = {}
_last_usable_focus_by_window = {}
# Complete focus-event trees captured only from NVDA's already-established
# focus object + globalVars.focusAncestors cache.  These are never built by
# synchronously climbing provider .parent properties during Alt+Tab delivery.
_focus_descendant_tree_by_window = {}
_focus_cache_write_generation = 0

# Desktop churn state. The serial advances once for every real user gesture.
# One same-icon name-only utterance is allowed per gesture; repeated automatic
# OneDrive/Explorer refresh focus events during the same idle period are dropped.
_desktop_input_serial = 0
_desktop_last_focus_key = None
_desktop_last_focus_input_serial = -1
_desktop_last_spoken_key = None
_desktop_last_spoken_input_serial = -1


def _first_string(sequence):
    """The first plain string in a speech sequence, or None.

    A sequence is a mix of strings and command objects, so the text is not
    reliably at index 0.
    """
    try:
        for item in sequence:
            if isinstance(item, str):
                return item
    except TypeError:
        pass
    return None


def _plain_strings(sequence):
    """Return non-empty plain strings from a mixed NVDA speech sequence."""
    try:
        return [item.strip() for item in sequence
                if isinstance(item, str) and item.strip()]
    except TypeError:
        return []


def _isDesktopIconView(obj):
    """True if obj is, or is inside, the classic desktop SysListView32."""
    # BEGIN FOCUS_ANCESTOR_COST_V1_DESKTOP
    # An application-owned main frame cannot be an Explorer desktop icon.
    # Use the existing native-only helpers before considering MSAA parents.
    try:
        if _application_owns_focus_speech(_root_window_handle(obj)):
            return False
    except Exception:
        # Unknown providers keep the original desktop-detection behavior.
        pass
    # END FOCUS_ANCESTOR_COST_V1_DESKTOP
    try:
        node = obj
        list_obj = None
        for _ in range(5):
            if node is None:
                break
            if getattr(node, "windowClassName", "") == "SysListView32":
                list_obj = node
                break
            node = node.parent
        if list_obj is None:
            return False

        # Prefer the Win32 parent chain; it is stable even when Explorer
        # recreates NVDAObject wrappers during a desktop refresh.
        hwnd = getattr(list_obj, "windowHandle", 0) or 0
        for _ in range(8):
            if not hwnd:
                break
            if winUser.getClassName(hwnd) in _DESKTOP_TOP_CLASSES:
                return True
            parent = winUser.getAncestor(hwnd, winUser.GA_PARENT)
            if not parent or parent == hwnd:
                break
            hwnd = parent

        # Fallback for NVDA/Windows builds where the native parent walk is
        # incomplete but the accessibility parent chain is available.
        top = list_obj
        for _ in range(8):
            if top is None:
                return False
            if getattr(top, "windowClassName", "") in _DESKTOP_TOP_CLASSES:
                return True
            top = top.parent
    except Exception:
        pass
    return False


def _is_native_desktop_foreground():
    """Return True only when the real Win32 foreground is the Explorer desktop."""
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return False

        def _native_class(window):
            if not window:
                return ""
            buf = ctypes.create_unicode_buffer(256)
            if not user32.GetClassNameW(int(window), buf, len(buf)):
                return ""
            return buf.value

        if _native_class(hwnd) in _DESKTOP_TOP_CLASSES:
            return True
        root = int(user32.GetAncestor(hwnd, 2) or 0)
        return bool(root and _native_class(root) in _DESKTOP_TOP_CLASSES)
    except Exception:
        return False


def _isDesktopListItem(obj):
    """True only for an individual icon in the classic desktop list.

    The native foreground gate is intentionally first.  Reading ``obj.role``
    from a stale IAccessible object can synchronously enter COM and block NVDA's
    MainThread for many seconds.  Non-desktop callers therefore return before
    touching any accessibility property.
    """
    if obj is None or not _is_native_desktop_foreground():
        return False
    try:
        # Check the cheap/native window class before the COM-backed role.
        if getattr(obj, "windowClassName", "") != "SysListView32":
            return False
        if obj.role != LISTITEM_ROLE:
            return False
    except Exception:
        return False
    return _isDesktopIconView(obj)
















def _desktopObjectKey(obj):
    """Stable identity for a desktop icon across recreated NVDAObject wrappers."""
    try:
        name = (obj.name or "").strip()
    except Exception:
        name = ""
    return (getattr(obj, "windowHandle", 0) or 0, name.casefold())


def _debugDesktop(message, *args):
    if DEBUG_DESKTOP_CHURN:
        log.info("conceptSphereQuiet desktop: " + message, *args)
    else:
        log.debug("conceptSphereQuiet desktop: " + message, *args)


def _desktopSelectionGestureKind(gesture):
    """Return "toggle" for Ctrl+Space, "select" for Space, or None."""
    try:
        identifiers = getattr(gesture, "identifiers", ()) or ()
        for identifier in identifiers:
            normalized = str(identifier).casefold().replace("ctrl", "control")
            key_part = normalized.rsplit(":", 1)[-1].replace(" ", "")
            key_parts = set(key_part.split("+"))
            if key_parts == {"control", "space"}:
                return "toggle"
            if key_parts == {"space"}:
                return "select"
    except Exception:
        pass

    # Fallback for keyboard gesture implementations that do not expose
    # identifiers in the usual NVDA form.
    try:
        key_name = (getattr(gesture, "mainKeyName", "") or "").casefold()
        modifiers = {
            str(item).casefold().replace("ctrl", "control")
            for item in (getattr(gesture, "modifierNames", ()) or ())
        }
        if key_name != "space":
            return None
        if modifiers == {"control"}:
            return "toggle"
        if not modifiers:
            return "select"
    except Exception:
        pass
    return None


def _desktopItemIsSelected(obj):
    """Return the selected state of a desktop icon."""
    try:
        selected_state = getattr(controlTypes.State, "SELECTED", None)
        if selected_state is not None:
            return selected_state in obj.states
    except Exception:
        pass
    try:
        return controlTypes.STATE_SELECTED in obj.states
    except Exception:
        return False


def _reportDesktopSelectionGesture(
    item_key,
    was_selected,
    gesture_kind,
    attempt=0,
):
    """Report the result of Ctrl+Space or plain Space on a desktop icon.

    Explorer's automatic desktop refresh emits the same selection/state events
    as genuine keyboard selection, so those native events stay suppressed.
    Ctrl+Space reports only the resulting selected state after the toggle. Plain
    Space waits for the focused icon to become selected and reports only
    "selected".
    """
    try:
        obj = api.getFocusObject()
        if not _isDesktopListItem(obj):
            return
        if _desktopObjectKey(obj) != item_key:
            return

        is_selected = _desktopItemIsSelected(obj)
        waiting_for_result = (
            is_selected == was_selected
            if gesture_kind == "toggle"
            else not is_selected
        )
        if (
            waiting_for_result
            and attempt < DESKTOP_SELECTION_REPORT_MAX_ATTEMPTS
        ):
            core.callLater(
                DESKTOP_SELECTION_REPORT_RETRY_MS,
                _reportDesktopSelectionGesture,
                item_key,
                was_selected,
                gesture_kind,
                attempt + 1,
            )
            return

        # Plain Space is a select action, not a toggle. Do not claim success if
        # Explorer did not actually select the icon within the retry window.
        if gesture_kind == "select" and not is_selected:
            _debugDesktop(
                "plain Space did not select desktop icon %r",
                getattr(obj, "name", None),
            )
            return

        name = (obj.name or "").strip()
        if not name:
            return
        state_text = "selected" if is_selected else "not selected"
        # Native desktop selection/state events are suppressed above because
        # OneDrive/Explorer refreshes can emit indistinguishable events without
        # user input. The explicit keyboard action reports only the resulting
        # state; the focused icon name was already spoken by normal navigation.
        message = state_text
        ui.message(message)
        _debugDesktop(
            "reported %s desktop selection for %r: %s",
            "Ctrl+Space" if gesture_kind == "toggle" else "Space",
            name,
            message,
        )
    except Exception:
        log.exception("conceptSphereQuiet desktop selection report failed")




def _shouldSuppressDesktopSpeech(sequence):
    """Drop unsolicited repeated name-only speech for the focused desktop icon."""
    global _desktop_last_spoken_key, _desktop_last_spoken_input_serial

    if not _is_native_desktop_foreground():
        return False
    try:
        obj = api.getFocusObject()
        if not _isDesktopListItem(obj):
            return False
        name = (obj.name or "").strip()
        strings = _plain_strings(sequence)
        if not name or strings != [name]:
            return False

        key = _desktopObjectKey(obj)
        if key != _desktop_last_spoken_key:
            _desktop_last_spoken_key = key
            _desktop_last_spoken_input_serial = _desktop_input_serial
            return False

        if _desktop_input_serial != _desktop_last_spoken_input_serial:
            _desktop_last_spoken_input_serial = _desktop_input_serial
            return False

        _debugDesktop("silenced repeated speech for %r", name)
        return True
    except Exception:
        log.exception("conceptSphereQuiet desktop speech guard failed")
        return False


def _appName(obj):
    return (getattr(getattr(obj, "appModule", None), "appName", "") or "").lower()


def _ia2class(obj):
    try:
        attrs = obj.IA2Attributes or {}
    except Exception:
        return ""
    try:
        return (attrs.get("class") or "").lower()
    except Exception:
        return ""


def _uiaAutomationId(obj):
    try:
        return getattr(obj, "UIAAutomationId", "") or ""
    except Exception:
        return ""


class QuietFolderModal(NVDAObject):
    """Shorten Start's expanded-folder ancestor to just ``expanded``."""

    def _get_name(self):
        return "expanded"

    def _get_roleText(self):
        return ""


class SilentContainer(NVDAObject):
    """A Start-menu container that should not be spoken as a focus ancestor."""

    def _get_isPresentableFocusAncestor(self):
        return False

    def _get_name(self):
        return ""


def _parse_sentinel(text):
    """Milliseconds requested, or None if this is not a sentinel."""
    if not text:
        return None
    for prefix in OPEN_PREFIXES:
        if text.startswith(prefix):
            body = text[len(prefix):]
            break
    else:
        return None
    if body.endswith(CLOSE_CHAR):
        body = body[:-1]
    try:
        return max(0, min(int(body), MAX_QUIET_MS))
    except ValueError:
        return None


def _parse_safe_quiet(text):
    """Milliseconds requested by MTQUIETSAFE, or None.

    This sentinel replaces controller-level cancelSpeech. It may cancel
    ordinary NVDA speech, but never a protected MiniTray announcement that is
    active or waiting in the queue.
    """
    if not text or not text.startswith(SAFE_QUIET_PREFIX):
        return None
    body = text[len(SAFE_QUIET_PREFIX):]
    if body.endswith(CLOSE_CHAR):
        body = body[:-1]
    try:
        return max(0, min(int(body), MAX_QUIET_MS))
    except ValueError:
        return None


def _parse_final(text):
    """Privileged announcement payload, or None when this is not MTFINAL."""
    if not text or not text.startswith(FINAL_PREFIX):
        return None
    payload = text[len(FINAL_PREFIX):]
    if payload.endswith(CLOSE_CHAR):
        payload = payload[:-1]
    return payload


def _parse_menu(text):
    """Return (quiet-tail milliseconds, spoken text), or None.

    MTMENU is intentionally distinct from MTFINAL. A tray popup moves focus
    before its opening phrase is requested. Handling cancellation and the
    delayed phrase inside NVDA guarantees that the cancellation is processed
    before—not after—the phrase reaches a background-threaded synthesizer.
    """
    if not text or not text.startswith(MENU_PREFIX):
        return None
    payload = text[len(MENU_PREFIX):]
    if payload.endswith(CLOSE_CHAR):
        payload = payload[:-1]
    try:
        tail_text, spoken_text = payload.split(":", 1)
        tail_ms = max(0, min(int(tail_text), MAX_QUIET_MS))
        return tail_ms, spoken_text
    except (TypeError, ValueError):
        return None



def _parse_close_menu(text):
    if not text or not text.startswith(CLOSE_MENU_PREFIX):
        return None
    payload = text[len(CLOSE_MENU_PREFIX):]
    if payload.endswith(CLOSE_CHAR):
        payload = payload[:-1]
    try:
        hwnd_text, spoken_text = payload.split(":", 1)
        return int(hwnd_text), spoken_text
    except (TypeError, ValueError):
        return None


def _parse_close_tray(text):
    if not text or not text.startswith(CLOSE_TRAY_PREFIX):
        return None
    payload = text[len(CLOSE_TRAY_PREFIX):]
    if payload.endswith(CLOSE_CHAR):
        payload = payload[:-1]
    try:
        hwnd_text, remove_text, spoken_text = payload.split(":", 2)
        return int(hwnd_text), bool(int(remove_text)), spoken_text
    except (TypeError, ValueError):
        return None


























def _minitray_queue_busy():
    return bool(
        _minitray_announcement_active
        or _minitray_announcement_scheduled
        or _minitray_announcement_queue
    )








def _estimate_focus_speech_ms(sequence):
    text = " ".join(_plain_strings(sequence))
    if not text:
        return RESTORE_FOCUS_MIN_MS
    words = len(text.split())
    punctuation = sum(text.count(ch) for ch in ".,;:!?-_")
    estimate = max(words * 185, len(text) * 24)
    estimate += punctuation * 60 + 150
    return max(RESTORE_FOCUS_MIN_MS, min(estimate, RESTORE_FOCUS_MAX_MS))






def _freeze_focus_speech_sequence(sequence):
    """Make a focus speech sequence safe to replay after a delayed title.

    Callback/cancellable commands are tied to the live NVDA event/object state.
    Edge's virtual buffer can invalidate them while the restore title is being
    spoken, so retain only stable speech commands and text.
    """
    frozen = []
    for item in sequence or []:
        if isinstance(item, CallbackCommand):
            continue
        # Avoid importing NVDA's internal cancellable command class by name;
        # its exact module/name has changed across NVDA releases.
        if "cancellablespeech" in type(item).__name__.casefold():
            continue
        frozen.append(item)
    return frozen


def _focus_sequence_is_meaningful(sequence):
    """Reject speech that contains no useful focus information.

    In particular, a nameless accessibility proxy with Role.UNKNOWN produces
    the literal NVDA role text "unknown". That is provider plumbing, not user
    focus, and must never become our deterministic restore announcement.
    """
    strings = [
        item.strip()
        for item in _plain_strings(sequence or [])
        if isinstance(item, str) and item.strip()
    ]
    if not strings:
        return False
    normalized = [item.casefold() for item in strings]
    if all(item == "unknown" for item in normalized):
        return False
    return True


def _restore_object_is_meaningful(obj):
    """True when an object represents a control worth announcing."""
    if obj is None or _generic_focus_is_container_only(obj):
        return False
    try:
        role = getattr(obj, "role", None)
        unknown = getattr(getattr(controlTypes, "Role", None), "UNKNOWN", None)
        name = (getattr(obj, "name", "") or "").strip()
        # A blank UNKNOWN object is commonly InputSiteWindowClass / provider
        # plumbing. It is never useful as the restored control.
        if unknown is not None and role == unknown and not name:
            return False
    except Exception:
        pass
    return True



def _window_process_id(hwnd):
    """Return the PID that owns an HWND, or 0."""
    if not hwnd:
        return 0
    pid = ctypes.c_ulong(0)
    try:
        ctypes.windll.user32.GetWindowThreadProcessId(
            int(hwnd),
            ctypes.byref(pid),
        )
    except Exception:
        return 0
    return int(pid.value or 0)


def _focus_cache_file_path():
    try:
        config_path = getattr(globalVars.appArgs, "configPath", "") or ""
    except Exception:
        config_path = ""
    if not config_path:
        return ""
    return os.path.join(config_path, RESTORE_FOCUS_CACHE_FILENAME)


def _persist_focus_cache(generation=None):
    """Persist only replay-safe focus text, never live NVDA provider objects."""
    global _focus_cache_write_generation
    if generation is not None and generation != _focus_cache_write_generation:
        return
    path = _focus_cache_file_path()
    if not path:
        return

    entries = []
    for hwnd, rec in list(_last_usable_focus_by_window.items()):
        try:
            hwnd = int(hwnd or 0)
            sequence = [
                item.strip()
                for item in _plain_strings(rec.get("sequence", []) or [])
                if isinstance(item, str) and item.strip()
            ]
            context_sequence = [
                item.strip()
                for item in _plain_strings(rec.get("context_sequence", []) or [])
                if isinstance(item, str) and item.strip()
            ]
            if not hwnd or not sequence or not _focus_sequence_is_meaningful(sequence):
                continue
            entries.append(
                {
                    "hwnd": hwnd,
                    "pid": int(rec.get("pid", 0) or 0),
                    "app": rec.get("app", "") or "",
                    "class": _window_class_name(hwnd),
                    "sequence": sequence,
                    "context_sequence": context_sequence,
                    "saved_at": time.time(),
                }
            )
        except Exception:
            continue

    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp_path = path + ".tmp"
        last_foreground = None
        try:
            hwnd = int(_last_real_foreground_hwnd or 0)
            if _startup_focus_target_is_eligible(hwnd):
                last_foreground = {
                    "hwnd": hwnd,
                    "pid": _window_process_id(hwnd),
                    "app": _window_process_name(hwnd),
                    "class": _window_class_name(hwnd),
                    "title": _window_text(hwnd),
                    "saved_at": time.time(),
                }
        except Exception:
            last_foreground = None
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(
                {"version": 2, "entries": entries, "last_foreground": last_foreground},
                f,
                ensure_ascii=False,
                indent=2,
            )
        os.replace(temp_path, path)
    except Exception:
        log.debugWarning("Unable to persist restore focus cache", exc_info=True)


def _schedule_focus_cache_persist():
    global _focus_cache_write_generation
    _focus_cache_write_generation += 1
    generation = _focus_cache_write_generation
    try:
        core.callLater(
            RESTORE_FOCUS_CACHE_WRITE_DELAY_MS,
            _persist_focus_cache,
            generation,
        )
    except Exception:
        pass


def _load_persistent_focus_cache():
    """Reload last control speech for still-live HWND/PID pairs after NVDA reload."""
    path = _focus_cache_file_path()
    if not path or not os.path.isfile(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        log.debugWarning("Unable to load restore focus cache", exc_info=True)
        return 0

    global _startup_focus_record
    _startup_focus_record = None
    try:
        rec = payload.get("last_foreground") if isinstance(payload, dict) else None
        if isinstance(rec, dict):
            hwnd = int(rec.get("hwnd", 0) or 0)
            pid = int(rec.get("pid", 0) or 0)
            if _startup_focus_target_is_eligible(hwnd):
                current_pid = _window_process_id(hwnd)
                current_app = _window_process_name(hwnd)
                current_class = _window_class_name(hwnd)
                saved_app = (rec.get("app", "") or "").casefold()
                saved_class = (rec.get("class", "") or "").casefold()
                if (not pid or not current_pid or pid == current_pid) and (
                    not saved_app or not current_app or saved_app == current_app
                ) and (
                    not saved_class or not current_class or saved_class == current_class
                ):
                    _startup_focus_record = {
                        "hwnd": hwnd,
                        "pid": current_pid or pid,
                        "app": current_app or saved_app,
                        "class": current_class or saved_class,
                        "title": _window_text(hwnd) or (rec.get("title", "") or ""),
                    }
                    log.info(
                        "Loaded startup foreground target: hwnd=%s app=%r class=%r title=%r",
                        hwnd,
                        _startup_focus_record.get("app", ""),
                        _startup_focus_record.get("class", ""),
                        _startup_focus_record.get("title", ""),
                    )
    except Exception:
        log.debugWarning("Unable to load startup foreground target", exc_info=True)

    loaded = 0
    for entry in payload.get("entries", []) if isinstance(payload, dict) else []:
        try:
            hwnd = int(entry.get("hwnd", 0) or 0)
            pid = int(entry.get("pid", 0) or 0)
            if not hwnd or not _window_exists(hwnd):
                continue
            current_pid = _window_process_id(hwnd)
            if pid and current_pid and pid != current_pid:
                continue
            current_app = _window_process_name(hwnd)
            saved_app = (entry.get("app", "") or "").casefold()
            if saved_app and current_app and saved_app != current_app:
                continue
            saved_class = (entry.get("class", "") or "").casefold()
            current_class = _window_class_name(hwnd)
            if saved_class and current_class and saved_class != current_class:
                continue
            sequence = [
                str(item)
                for item in (entry.get("sequence", []) or [])
                if isinstance(item, str) and item.strip()
            ]
            context_sequence = [
                str(item)
                for item in (entry.get("context_sequence", []) or [])
                if isinstance(item, str) and item.strip()
            ]
            if not sequence or not _focus_sequence_is_meaningful(sequence):
                continue
            _last_usable_focus_by_window[hwnd] = {
                "obj": None,
                "sequence": sequence,
                "context_sequence": context_sequence,
                "signature": None,
                "source": "persistent focus cache",
                "app": current_app or saved_app,
                "pid": current_pid or pid,
                "time": time.monotonic(),
                "persistent": True,
            }
            loaded += 1
        except Exception:
            continue

    if loaded:
        log.info("Loaded persistent restore focus cache: entries=%s", loaded)
    return loaded


def _is_nvda_log_viewer_hwnd(hwnd):
    """Return True only for this NVDA process's native Log Viewer top-level HWND."""
    hwnd = int(hwnd or 0)
    if not hwnd or not _window_exists(hwnd):
        return False
    try:
        if int(_window_process_id(hwnd) or 0) != int(os.getpid()):
            return False
    except Exception:
        return False
    if _window_text(hwnd).strip().casefold() != "nvda log viewer":
        return False
    return _window_class_name(hwnd).startswith("wxwindow")


def _nvda_log_viewer_is_visible(hwnd):
    """Return True while the NVDA Log Viewer top-level window is still shown."""
    hwnd = int(hwnd or 0)
    if not _is_nvda_log_viewer_hwnd(hwnd):
        return False
    try:
        return bool(ctypes.windll.user32.IsWindowVisible(hwnd))
    except Exception:
        # If visibility cannot be queried, treat an existing Log Viewer HWND as
        # still open so recovery never declares success prematurely.
        return True


def _focused_nvda_log_viewer_hwnd():
    """Find the Log Viewer from NVDA logical focus before trusting OS foreground."""
    candidates = []
    try:
        focus = api.getFocusObject()
    except Exception:
        focus = None
    if focus is not None:
        try:
            root = int(_root_window_handle(focus) or 0)
        except Exception:
            root = 0
        if root:
            candidates.append(root)
        try:
            hwnd = int(getattr(focus, "windowHandle", 0) or 0)
        except Exception:
            hwnd = 0
        if hwnd:
            try:
                hwnd = int(ctypes.windll.user32.GetAncestor(hwnd, 2) or hwnd)  # GA_ROOT
            except Exception:
                pass
            candidates.append(hwnd)

    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0
    if foreground:
        candidates.append(foreground)

    seen = set()
    for hwnd in candidates:
        hwnd = int(hwnd or 0)
        if not hwnd or hwnd in seen:
            continue
        seen.add(hwnd)
        if _is_nvda_log_viewer_hwnd(hwnd):
            return hwnd
    return 0


def _nvda_log_viewer_return_target(viewer):
    """Prefer the real current app foreground, then the remembered real window."""
    viewer = int(viewer or 0)
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0
    if (
        foreground
        and foreground != viewer
        and _startup_focus_target_is_eligible(foreground)
    ):
        return foreground

    target = int(_last_real_foreground_hwnd or 0)
    if (
        target
        and target != viewer
        and _startup_focus_target_is_eligible(target)
    ):
        return target
    return 0


def _wx_top_level_for_hwnd(hwnd):
    """Return NVDA's wx top-level object for HWND, when it is still alive."""
    hwnd = int(hwnd or 0)
    if not hwnd:
        return None
    try:
        windows = tuple(wx.GetTopLevelWindows())
    except Exception:
        return None
    for window in windows:
        try:
            try:
                candidate = int(window.GetHandle() or 0)
            except Exception:
                candidate = int(getattr(window, "Handle", 0) or 0)
            if candidate == hwnd:
                return window
        except Exception:
            continue
    return None


def _finish_nvda_log_viewer_close_restore(generation, reason):
    global _nvda_log_viewer_close_state
    state = _nvda_log_viewer_close_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return
    log.info(
        "NVDA Log Viewer close return ended: generation=%s reason=%s "
        "gesture=%s viewer=%s target=%s targetTitle=%r attempts=%s "
        "closeRequests=%s activated=%s fastClosePosted=%s returnSpoken=%s",
        generation,
        reason,
        state.get("close_gesture", ""),
        state.get("viewer_hwnd", 0),
        state.get("target_hwnd", 0),
        state.get("target_title", ""),
        state.get("attempt", 0),
        state.get("close_requests", 0),
        state.get("activated", False),
        state.get("fast_close_posted", False),
        state.get("return_spoken", False),
    )
    _nvda_log_viewer_close_state = None


def _request_nvda_log_viewer_close(generation, force=False):
    """Close the actual wx Log Viewer on NVDA's GUI thread."""
    state = _nvda_log_viewer_close_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return False
    viewer = int(state.get("viewer_hwnd", 0) or 0)
    if not viewer or not _nvda_log_viewer_is_visible(viewer):
        return True

    state["close_requests"] = int(state.get("close_requests", 0) or 0) + 1
    request_no = int(state["close_requests"])
    window = _wx_top_level_for_hwnd(viewer)
    if window is not None:
        try:
            result = window.Close(bool(force))
            log.info(
                "Requested direct wx Log Viewer close: generation=%s gesture=%s "
                "viewer=%s request=%s force=%s result=%r",
                generation,
                state.get("close_gesture", ""),
                viewer,
                request_no,
                bool(force),
                result,
            )
            return True
        except Exception:
            log.debugWarning(
                "Unable to close NVDA Log Viewer through wx; falling back to WM_CLOSE",
                exc_info=True,
            )

    try:
        user32 = ctypes.windll.user32
        result = bool(user32.PostMessageW(viewer, 0x0010, 0, 0))  # WM_CLOSE
        log.info(
            "Posted WM_CLOSE to NVDA Log Viewer: generation=%s gesture=%s "
            "viewer=%s request=%s result=%s",
            generation,
            state.get("close_gesture", ""),
            viewer,
            request_no,
            result,
        )
        return result
    except Exception:
        log.debugWarning("Unable to post WM_CLOSE to NVDA Log Viewer", exc_info=True)
        return False


def _activate_nvda_log_viewer_return_target(generation):
    """Explicitly reactivate the saved application after the viewer is closed."""
    state = _nvda_log_viewer_close_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return False
    target = int(state.get("target_hwnd", 0) or 0)
    if not target or not _startup_focus_target_is_eligible(target):
        return False
    try:
        user32 = ctypes.windll.user32
        if user32.IsIconic(target):
            user32.ShowWindow(target, 9)  # SW_RESTORE
        user32.BringWindowToTop(target)
        result = bool(user32.SetForegroundWindow(target))
        state["activated"] = True
        log.info(
            "Activated application after NVDA Log Viewer close: generation=%s "
            "gesture=%s target=%s targetTitle=%r setForegroundResult=%s",
            generation,
            state.get("close_gesture", ""),
            target,
            _window_text(target),
            result,
        )
        return True
    except Exception:
        log.debugWarning(
            "Unable to activate application after NVDA Log Viewer close",
            exc_info=True,
        )
        return False


def _announce_nvda_log_viewer_return_target(generation):
    """Speak the restored application with the normal deterministic window-focus model."""
    state = _nvda_log_viewer_close_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return False
    if state.get("return_spoken"):
        return True

    target = int(state.get("target_hwnd", 0) or 0)
    if not target or not _startup_focus_target_is_eligible(target):
        return False

    # The Log Viewer utterance may still have buffered audio even though its wx
    # frame is already gone.  Clear it before starting the restored-window
    # presentation so the title cannot be queued behind stale Log Viewer speech.
    try:
        if _orig_cancel_speech is not None:
            _orig_cancel_speech()
    except Exception:
        pass

    # Reuse the exact ordinary foreground model rather than inventing a second
    # presentation path.  This gives us title -> current focused control and all
    # of the existing Chromium/terminal/editor normalization and dedupe behavior.
    if not _start_window_focus_transaction(
        target,
        source="NVDA Log Viewer close restore",
        announce_title=True,
    ):
        return False

    window_state = _window_focus_state
    if window_state is None:
        return False
    window_generation = int(window_state.get("generation", 0) or 0)

    # Focus was either natively restored or explicitly synchronized immediately
    # before this call. Capture it now so a browser that emits no fresh focus
    # event after SetForegroundWindow still gets its descendant announced.
    try:
        _window_focus_capture_current_focus(window_generation)
    except Exception:
        log.debugWarning(
            "Unable to capture restored focus after NVDA Log Viewer close",
            exc_info=True,
        )

    title = (_window_text(target) or state.get("target_title", "") or "").strip()
    if title:
        _window_focus_speak_title(
            window_generation,
            title,
            "NVDA Log Viewer close restore",
        )
    else:
        # No usable caption: skip the title gate but still deliver the focused
        # descendant through the existing window-focus transaction.
        window_state["phase"] = "title_wait_focus"
        window_state["title_text"] = ""
        window_state["focus_not_before"] = time.monotonic()
        core.callLater(0, _window_focus_try_deliver, window_generation)

    state["return_spoken"] = True
    log.info(
        "Scheduled restored application speech after NVDA Log Viewer close: "
        "generation=%s target=%s title=%r windowFocusGeneration=%s",
        generation,
        target,
        title,
        window_generation,
    )
    return True


def _nvda_log_viewer_close_sync_focus(generation):
    """Repair NVDA focus only after the viewer is closed and the target is foreground."""
    state = _nvda_log_viewer_close_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return

    viewer = int(state.get("viewer_hwnd", 0) or 0)
    target = int(state.get("target_hwnd", 0) or 0)
    if _nvda_log_viewer_is_visible(viewer):
        # The close has not completed after all. Never synchronize through a
        # still-live viewer; return to the bounded close poll instead.
        state["activated"] = False
        core.callLater(
            NVDA_LOG_VIEWER_CLOSE_RESTORE_RETRY_MS,
            _nvda_log_viewer_close_restore_poll,
            generation,
            int(state.get("attempt", 0) or 0) + 1,
        )
        return
    if not target or not _startup_focus_target_is_eligible(target):
        _finish_nvda_log_viewer_close_restore(generation, "remembered target no longer eligible")
        try:
            _restore_startup_desktop_focus()
        except Exception:
            pass
        return

    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0
    if foreground != target:
        if foreground and _startup_focus_target_is_eligible(foreground):
            _finish_nvda_log_viewer_close_restore(
                generation,
                "another genuine application became foreground after close",
            )
            return
        if int(state.get("attempt", 0) or 0) < NVDA_LOG_VIEWER_CLOSE_RESTORE_MAX_ATTEMPTS:
            state["activated"] = False
            core.callLater(
                NVDA_LOG_VIEWER_CLOSE_RESTORE_RETRY_MS,
                _nvda_log_viewer_close_restore_poll,
                generation,
                int(state.get("attempt", 0) or 0) + 1,
            )
            return
        _finish_nvda_log_viewer_close_restore(generation, "foreground activation timed out")
        return

    try:
        focus = api.getFocusObject()
        focus_root = int(_root_window_handle(focus) or 0) if focus is not None else 0
        focus_pid = int(getattr(focus, "processID", 0) or 0) if focus is not None else 0
    except Exception:
        focus_root = 0
        focus_pid = 0

    if focus_root == target:
        _announce_nvda_log_viewer_return_target(generation)
        _finish_nvda_log_viewer_close_restore(generation, "native NVDA focus reached target")
        return

    # Only override NVDA's cache when it is still stranded on the closed viewer,
    # NVDA itself, or PID 0. Never steal focus from another genuine process.
    if focus_pid not in (0, int(os.getpid())):
        _finish_nvda_log_viewer_close_restore(
            generation,
            "NVDA focus moved to another genuine process; no cache override",
        )
        return

    try:
        if _sync_nvda_to_startup_window(target):
            log.info(
                "Synchronized NVDA focus after Log Viewer close: generation=%s "
                "target=%s title=%r previousFocusRoot=%s previousFocusPid=%s",
                generation,
                target,
                _window_text(target),
                focus_root,
                focus_pid,
            )
    except Exception:
        log.debugWarning(
            "Unable to synchronize NVDA after Log Viewer close",
            exc_info=True,
        )
    _announce_nvda_log_viewer_return_target(generation)
    _finish_nvda_log_viewer_close_restore(generation, "post-close NVDA focus sync complete")


def _nvda_log_viewer_close_restore_poll(generation, attempt=0):
    """Verify viewer closure first; only then restore the underlying application."""
    state = _nvda_log_viewer_close_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return

    viewer = int(state.get("viewer_hwnd", 0) or 0)
    target = int(state.get("target_hwnd", 0) or 0)
    attempt = int(attempt)
    state["attempt"] = attempt

    # This is the key v74 fix: GetForegroundWindow() may already equal target
    # while NVDA logical focus and the visible wx frame are still the Log Viewer.
    # Never declare success until that viewer HWND is actually gone or hidden.
    if _nvda_log_viewer_is_visible(viewer):
        if attempt in {3, NVDA_LOG_VIEWER_CLOSE_FORCE_AFTER_ATTEMPT}:
            _request_nvda_log_viewer_close(
                generation,
                force=attempt >= NVDA_LOG_VIEWER_CLOSE_FORCE_AFTER_ATTEMPT,
            )
        if attempt >= NVDA_LOG_VIEWER_CLOSE_RESTORE_MAX_ATTEMPTS:
            _finish_nvda_log_viewer_close_restore(
                generation,
                "Log Viewer remained visible after direct close requests",
            )
            return
        core.callLater(
            NVDA_LOG_VIEWER_CLOSE_RESTORE_RETRY_MS,
            _nvda_log_viewer_close_restore_poll,
            generation,
            attempt + 1,
        )
        return

    if not target or not _startup_focus_target_is_eligible(target):
        _finish_nvda_log_viewer_close_restore(generation, "remembered target no longer eligible")
        try:
            _restore_startup_desktop_focus()
        except Exception:
            pass
        return

    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0

    # If the user genuinely moved to another application while the close was in
    # progress, respect that newer choice. Otherwise, explicitly activate target
    # even when Windows already claims it is foreground; that re-establishes the
    # native focus relationship that was missing in the failing trace.
    if (
        foreground
        and foreground != target
        and _startup_focus_target_is_eligible(foreground)
    ):
        _finish_nvda_log_viewer_close_restore(
            generation,
            "native close reached another genuine application",
        )
        return

    _activate_nvda_log_viewer_return_target(generation)
    core.callLater(
        NVDA_LOG_VIEWER_CLOSE_RESTORE_SYNC_MS,
        _nvda_log_viewer_close_sync_focus,
        generation,
    )


def _begin_nvda_log_viewer_close(generation):
    """GUI-thread entry point for the consumed Log Viewer close gesture."""
    state = _nvda_log_viewer_close_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return
    _request_nvda_log_viewer_close(generation, force=False)
    core.callLater(
        NVDA_LOG_VIEWER_CLOSE_RESTORE_RETRY_MS,
        _nvda_log_viewer_close_restore_poll,
        generation,
        0,
    )


def _arm_nvda_log_viewer_close_restore(gesture):
    """Consume Escape/Alt+F4 when NVDA logical focus is inside its Log Viewer."""
    global _nvda_log_viewer_close_generation, _nvda_log_viewer_close_state
    try:
        keys = _normalized_gesture_keys(gesture)
        if keys == frozenset({"escape"}):
            close_gesture = "escape"
        elif _is_alt_f4_gesture(gesture):
            close_gesture = "alt+f4"
        else:
            return False
    except Exception:
        return False

    viewer = _focused_nvda_log_viewer_hwnd()
    if not viewer:
        return False

    target = _nvda_log_viewer_return_target(viewer)
    _nvda_log_viewer_close_generation += 1
    generation = int(_nvda_log_viewer_close_generation)
    _nvda_log_viewer_close_state = {
        "generation": generation,
        "viewer_hwnd": viewer,
        "target_hwnd": target,
        "target_title": _window_text(target) if target else "",
        "armed_at": time.monotonic(),
        "close_gesture": close_gesture,
        "attempt": 0,
        "close_requests": 0,
        "activated": False,
        "return_spoken": False,
        "fast_close_posted": False,
    }
    log.info(
        "Consumed NVDA Log Viewer close gesture: generation=%s gesture=%s "
        "viewer=%s osForeground=%s target=%s targetTitle=%r",
        generation,
        close_gesture,
        viewer,
        int(winUser.getForegroundWindow() or 0),
        target,
        _window_text(target) if target else "",
    )

    if close_gesture == "escape":
        # Escape is an explicit request to dismiss the viewer NOW. Bypass this
        # plugin's cancellation guards so an in-progress title/log-line utterance
        # stops at key-down instead of finishing before the wx close callback.
        try:
            if _orig_cancel_speech is not None:
                _orig_cancel_speech()
        except Exception:
            log.debugWarning(
                "Unable to cancel speech for immediate NVDA Log Viewer Escape",
                exc_info=True,
            )

        # Posting WM_CLOSE is thread-safe and puts the native close message into
        # wx's queue immediately from the input-hook path. The GUI-thread helper
        # below remains as the lifecycle-aware fallback/retry and will simply see
        # an already-hidden/destroyed frame when this fast path wins.
        try:
            posted = bool(ctypes.windll.user32.PostMessageW(viewer, 0x0010, 0, 0))
            _nvda_log_viewer_close_state["fast_close_posted"] = posted
            log.info(
                "Posted immediate WM_CLOSE for NVDA Log Viewer Escape: "
                "generation=%s viewer=%s result=%s",
                generation,
                viewer,
                posted,
            )
        except Exception:
            log.debugWarning(
                "Unable to post immediate WM_CLOSE for NVDA Log Viewer Escape",
                exc_info=True,
            )

    core.callLater(0, _begin_nvda_log_viewer_close, generation)
    return True

def _startup_focus_target_is_eligible(hwnd):
    """Return True for a visible top-level application window worth restoring."""
    hwnd = int(hwnd or 0)
    if not hwnd or not _window_exists(hwnd):
        return False
    try:
        root = int(ctypes.windll.user32.GetAncestor(hwnd, 2) or hwnd)
    except Exception:
        root = hwnd
    if root != hwnd:
        hwnd = root
    if _alt_tab_is_switcher_hwnd(hwnd):
        return False
    if _window_class_name(hwnd) in WINDOW_FOCUS_EXCLUDED_CLASSES:
        return False
    try:
        pid = int(_window_process_id(hwnd) or 0)
    except Exception:
        pid = 0
    if pid and pid == os.getpid():
        # Never persist NVDA's own Exit/Find/settings windows as the
        # application to restore after a restart.
        return False
    try:
        app_name = (_window_process_name(hwnd) or "").casefold()
    except Exception:
        app_name = ""
    if app_name in STARTUP_FOCUS_EXCLUDED_APPS:
        return False
    try:
        user32 = ctypes.windll.user32
        if not user32.IsWindowVisible(hwnd):
            return False
        # Never restore a minimized window at NVDA startup. A minimized saved
        # application is treated as unavailable and startup falls back to the
        # Desktop instead of changing the user's window state.
        if user32.IsIconic(hwnd):
            return False
    except Exception:
        pass
    return bool((_window_text(hwnd) or "").strip())


def _remember_last_real_foreground(hwnd, source="event"):
    global _last_real_foreground_hwnd
    hwnd = int(hwnd or 0)
    if not _startup_focus_target_is_eligible(hwnd):
        return False
    _last_real_foreground_hwnd = hwnd
    log.debug(
        "Remembered real foreground for NVDA restart: hwnd=%s source=%s title=%r",
        hwnd,
        source,
        _window_text(hwnd),
    )
    return True


def _topmost_startup_focus_window():
    """Return the first eligible visible top-level window in current Z order.

    Retained as a utility for compatibility/debugging. Startup restoration
    intentionally does not use this fallback anymore; invalid/minimized saved
    targets go to the Desktop.
    """
    user32 = ctypes.windll.user32
    hwnd = int(user32.GetTopWindow(0) or 0)
    visited = 0
    while hwnd and visited < 256:
        visited += 1
        if _startup_focus_target_is_eligible(hwnd):
            return hwnd
        try:
            hwnd = int(user32.GetWindow(hwnd, 2) or 0)  # GW_HWNDNEXT
        except Exception:
            break
    return 0


def _startup_speech_guard_active():
    # This deadline is a real hard ceiling. A failed restore must never leave
    # NVDA globally silent merely because the pending flag is still True.
    return bool(
        _startup_speech_guard_until
        and time.monotonic() < float(_startup_speech_guard_until or 0.0)
    )


def _focus_transition_vbuf_state(owner, generation):
    if owner == "alt-tab":
        state = _alt_tab_state
    elif owner == "window-focus":
        state = _window_focus_state
    else:
        return None
    if state is None or int(state.get("generation", 0) or 0) != int(generation or 0):
        return None
    return state


def _poll_focus_transition_say_all(owner, generation, token):
    """Stop any delayed page-load Say All while a deterministic focus owns UI."""
    state = _focus_transition_vbuf_state(owner, generation)
    if state is None or state.get("vbuf_guard_token") != token:
        return
    if token not in _browser_restore_guard_tokens:
        return
    _stop_active_say_all("%s deterministic focus" % owner)
    core.callLater(
        FOCUS_TRANSITION_SAYALL_POLL_MS,
        _poll_focus_transition_say_all,
        owner,
        generation,
        token,
    )


def _arm_focus_transition_vbuf_guard(owner, generation):
    """Freeze virtual-buffer auto behavior before deterministic focus handling."""
    token = ("focus-transition", str(owner), int(generation or 0))
    _stop_active_say_all("%s pre-transition" % owner)
    if not _acquire_virtual_buffer_guard(token, BROWSER_RESTORE_VB_KEYS):
        return None
    log.info(
        "Deterministic virtual-buffer guard armed: owner=%s generation=%s ",
        owner,
        generation,
    )
    core.callLater(
        FOCUS_TRANSITION_SAYALL_POLL_MS,
        _poll_focus_transition_say_all,
        owner,
        generation,
        token,
    )
    return token


def _release_focus_transition_vbuf_guard(state, reason):
    if not state:
        return
    token = state.get("vbuf_guard_token")
    if not token:
        return
    state["vbuf_guard_token"] = None
    restored = _release_virtual_buffer_guard(token)
    log.info(
        "Deterministic virtual-buffer guard released: owner=%s generation=%s reason=%s restored=%s",
        token[1] if len(token) > 1 else "",
        state.get("generation", 0),
        reason,
        restored,
    )


def _release_startup_browser_guard(generation, reason="completed"):
    global _startup_browser_guard_token
    token = _startup_browser_guard_token
    if not token:
        return
    # Do not let an old timer release a newer startup transaction's guard.
    try:
        token_generation = int(token[1])
    except Exception:
        token_generation = int(generation or 0)
    if int(generation or 0) and token_generation != int(generation or 0):
        return
    _startup_browser_guard_token = None
    try:
        restored = _release_virtual_buffer_guard(token)
    except Exception:
        restored = {}
    log.info(
        "NVDA startup browser guard released: generation=%s reason=%s restored=%s",
        generation,
        reason,
        restored,
    )


def _arm_startup_speech_guard(generation, target_hwnd):
    global _startup_speech_guard_generation, _startup_speech_guard_until
    global _startup_browser_guard_token
    global _startup_chromium_focus_fragments, _startup_chromium_target_hwnd
    _startup_speech_guard_generation = int(generation or 0)
    _startup_speech_guard_until = (
        time.monotonic() + STARTUP_SPEECH_GUARD_MAX_MS / 1000.0
    )
    _stop_active_say_all("NVDA startup focus restore")

    target_hwnd = int(target_hwnd or 0)
    _startup_chromium_focus_fragments = []
    _startup_chromium_target_hwnd = (
        target_hwnd
        if target_hwnd and _window_class_name(target_hwnd).casefold() == "chrome_widgetwin_1"
        else 0
    )
    if target_hwnd and _window_process_name(target_hwnd) in BROWSER_RESTORE_APPS:
        token = ("startup-focus", int(generation or 0))
        try:
            if _acquire_virtual_buffer_guard(token, BROWSER_RESTORE_VB_KEYS):
                _startup_browser_guard_token = token
                log.info(
                    "NVDA startup browser guard armed: generation=%s hwnd=%s app=%s",
                    generation,
                    target_hwnd,
                    _window_process_name(target_hwnd),
                )
        except Exception:
            log.debugWarning("Unable to arm NVDA startup browser guard", exc_info=True)


def _finish_startup_speech_guard(generation, reason="completed"):
    global _startup_speech_guard_until
    if int(generation or 0) != int(_startup_speech_guard_generation or 0):
        return
    _startup_speech_guard_until = 0.0
    _release_startup_browser_guard(generation, reason)
    log.info(
        "NVDA startup speech guard released: generation=%s reason=%s",
        generation,
        reason,
    )


def _build_startup_focus_snapshot(target_hwnd, synchronized_obj=None):
    """Build one callback-free title + actual-focus snapshot after NVDA reload."""
    target_hwnd = int(target_hwnd or 0)
    if (
        target_hwnd
        and synchronized_obj is not None
        and _focus_belongs_to_window(synchronized_obj, target_hwnd)
    ):
        obj, source = synchronized_obj, "synchronized"
    else:
        obj, source = (
            _resolve_startup_focus_object(target_hwnd)
            if target_hwnd
            else (None, "desktop")
        )

    policy_started = time.monotonic()
    custom = _focus_policy_call("startup_snapshot", target_hwnd, obj)
    policy_elapsed_ms = int((time.monotonic() - policy_started) * 1000)
    if policy_elapsed_ms >= 250:
        log.info(
            "Slow NVDA startup snapshot policy: hwnd=%s elapsedMs=%s",
            target_hwnd,
            policy_elapsed_ms,
        )
    if custom is not None:
        return custom

    # Chromium startup must use the same focus presentation model as Alt+Tab.
    # The startup guard has already collected NVDA's native document/landmark/
    # browse-caret fragments; combine those with the actual current focus object
    # without walking Chromium's accessibility parents.
    if target_hwnd and _window_class_name(target_hwnd).casefold() == "chrome_widgetwin_1":
        fragments = list(_startup_chromium_focus_fragments or [])
        normalized, _focus_key = _build_normalized_chromium_focus(
            fragments,
            target_hwnd,
            _window_text(target_hwnd),
            obj=obj,
        )
        title = (_window_text(target_hwnd) or "").strip()
        result = []
        if title:
            result.append(title if title[-1:] in ".!?;:" else title + ".")
        result.extend(normalized)
        if result:
            return _freeze_focus_speech_sequence(result), "chromium normalized native"
    if obj is None:
        try:
            obj = api.getFocusObject()
        except Exception:
            obj = None

    context = []
    leaf = []
    if obj is not None:
        try:
            if _focus_hierarchy_object_is_leaf(obj):
                context, _context_source = _build_focus_container_sequence(obj, target_hwnd)
                prepared, sequence, _speech_source = _build_focus_sequence_from_object(obj)
                if prepared and sequence:
                    leaf = list(sequence)
            else:
                prepared, sequence, _speech_source = _build_focus_sequence_from_object(obj)
                if prepared and sequence:
                    kind = _focus_hierarchy_sequence_kind(sequence, target_hwnd, obj=obj)
                    if kind == "context":
                        context = list(sequence)
                    else:
                        leaf = list(sequence)
        except Exception:
            log.debugWarning("Unable to build NVDA startup focus snapshot", exc_info=True)

    if context:
        context = _focus_hierarchy_strip_window_prefix(context, target_hwnd)
    if leaf:
        leaf = _focus_hierarchy_strip_window_prefix(leaf, target_hwnd)
    if context and leaf:
        focus_sequence = _focus_hierarchy_punctuate_context(context) + leaf
    else:
        focus_sequence = context or leaf

    title = (_window_text(target_hwnd) or "").strip() if target_hwnd else ""
    result = []
    if title:
        result.append(title if title[-1:] in ".!?;:" else title + ".")
    result.extend(focus_sequence)
    # A desktop fallback may not have a useful Win32 title. Preserve NVDA's own
    # focus presentation in that case rather than synthesizing a label.
    if not result and obj is not None:
        try:
            prepared, sequence, _speech_source = _build_focus_sequence_from_object(obj)
            if prepared and sequence:
                result.extend(sequence)
        except Exception:
            pass
    return _freeze_focus_speech_sequence(result), source


def _speak_startup_focus_snapshot(
    generation,
    target_hwnd,
    reason="startup restore",
    synchronized_obj=None,
):
    if _foreground_application_owns_focus_speech():
        _yield_application_focus_speech()
        return False
    global _startup_speech_guard_until
    if int(generation or 0) != int(_startup_speech_guard_generation or 0):
        return
    _stop_active_say_all("NVDA startup focus snapshot")
    try:
        if _orig_cancel_speech is not None:
            _orig_cancel_speech()
    except Exception:
        pass
    sequence, source = _build_startup_focus_snapshot(
        target_hwnd,
        synchronized_obj=synchronized_obj,
    )
    if sequence and _orig_speak is not None:
        duration_ms = _estimate_alt_tab_speech_ms(sequence)
        _startup_speech_guard_until = time.monotonic() + (
            duration_ms + STARTUP_SPEECH_POST_SAFETY_MS
        ) / 1000.0
        log.info(
            "NVDA startup deterministic focus spoken: generation=%s hwnd=%s source=%s speech=%r",
            generation,
            target_hwnd,
            source,
            _plain_strings(sequence),
        )
        _orig_speak(sequence)
        core.callLater(
            duration_ms + STARTUP_SPEECH_POST_SAFETY_MS,
            _finish_startup_speech_guard,
            generation,
            reason,
        )
    else:
        _finish_startup_speech_guard(generation, reason + " no speech")


def _application_owns_focus_speech(hwnd):
    """Read an application's native opt-out marker without importing another add-on."""
    try:
        hwnd = int(hwnd or 0)
        if not hwnd or not winUser.isWindow(hwnd):
            return False
        reader = ctypes.WINFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_wchar_p)(
            ("GetPropW", ctypes.windll.user32))
        return int(reader(hwnd, "NVDA.ApplicationOwnsFocusSpeech.v1") or 0) == 1
    except Exception:
        return False


def _window_is_dialog_like(hwnd):
    """Recognize dialogs without rebuilding MSAA objects on every typed key."""
    global _dialog_role_cache
    hwnd = int(hwnd or 0)
    if not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
            if _dialog_role_cache is not None and _dialog_role_cache[0][0] == hwnd:
                _dialog_role_cache = None
            return False
    except Exception:
        _dialog_role_cache = None
        return False
    window_class = _window_class_name(hwnd)
    if window_class == "#32770":
        return True
    # An application-owned main frame is already known not to be a dialog.
    # Do not create two cross-process MSAA objects on every speech packet.
    if _application_owns_focus_speech(hwnd):
        return False

    # Cache only the current foreground, never background dialog enumeration.
    # Identity/liveness checks are native Win32 calls and cached Python refs.
    # Focus events and top-level mutations invalidate before native dispatch.
    cache_key = None
    focus_obj = None
    generation = _dialog_role_cache_generation
    try:
        if int(winUser.getForegroundWindow() or 0) == hwnd:
            pid = int(_window_process_id(hwnd) or 0)
            if pid:
                cache_key = (hwnd, pid, window_class)
                focus_obj = api.getFocusObject()
    except Exception:
        pass
    cached = _dialog_role_cache
    if cache_key is not None and cached is not None:
        if cached[0] == cache_key and cached[1] is focus_obj:
            return cached[2]

    result = False
    reliable = True
    try:
        import NVDAObjects.IAccessible as iaObjects
        dialog_role = getattr(getattr(controlTypes, "Role", None), "DIALOG", None)
        if dialog_role is None:
            return False
        for object_id in (winUser.OBJID_CLIENT, winUser.OBJID_WINDOW):
            try:
                obj = iaObjects.getNVDAObjectFromEvent(hwnd, object_id, winUser.CHILDID_SELF)
                role = getattr(obj, "role", None) if obj is not None else None
            except Exception:
                role = None
            if role is None:
                reliable = False
            elif role == dialog_role:
                result = True
                reliable = True
                break
    except Exception:
        reliable = False
    if (cache_key is not None and reliable
            and generation == _dialog_role_cache_generation):
        _dialog_role_cache = (cache_key, focus_obj, result)
    return result


def _native_nvda_dialog_handling_active(hwnd=None):
    """Return True when the current/selected top-level should be left to NVDA.

    This helper is intentionally policy-only: it never synthesizes focus, speaks,
    cancels speech, or walks descendants.  Callers use it solely to bypass the
    plugin's window/dialog ownership layers.
    """
    if not NATIVE_NVDA_DIALOG_HANDLING:
        return False
    if hwnd is None:
        try:
            hwnd = int(winUser.getForegroundWindow() or 0)
            if _active_standard_dialog_hwnd(hwnd):
                return True
        except Exception:
            hwnd = 0
    try:
        hwnd = int(hwnd or 0)
    except Exception:
        hwnd = 0
    return bool(hwnd and _window_is_dialog_like(hwnd))


def _active_standard_dialog_hwnd(foreground=None):
    """Resolve a Win32 dialog from the foreground or its live keyboard focus.

    Control Panel can expose the parent window as foreground while the
    foreground input queue already has keyboard focus in the properties sheet.
    Trust only the live input queue, not a caption, provider PID, or merely
    visible background dialog.
    """
    if not NATIVE_NVDA_DIALOG_HANDLING:
        return 0
    try:
        current = int(winUser.getForegroundWindow() or 0)
        if not current or (foreground is not None and current != foreground):
            return 0
        user32 = ctypes.windll.user32
        if _window_class_name(current) == "#32770" and user32.IsWindowVisible(current):
            return current

        info = _GUIThreadInfo()
        info.cbSize = ctypes.sizeof(info)
        get_info = user32.GetGUIThreadInfo
        get_info.argtypes = (wintypes.DWORD, ctypes.POINTER(_GUIThreadInfo))
        get_info.restype = wintypes.BOOL
        if not get_info(0, ctypes.byref(info)):
            return 0
        focused = int(info.hwndFocus or 0)
        active = int(info.hwndActive or 0)
        if not focused or not active:
            return 0
        get_ancestor = user32.GetAncestor
        get_ancestor.argtypes = (wintypes.HWND, wintypes.UINT)
        get_ancestor.restype = wintypes.HWND
        root = int(get_ancestor(focused, 2) or focused)  # GA_ROOT
        active_root = int(get_ancestor(active, 2) or active)
        if (
            active_root in (current, root)
            and _window_class_name(root) == "#32770"
            and user32.IsWindowVisible(root)
            and int(winUser.getForegroundWindow() or 0) == current
        ):
            return root
    except Exception:
        # A foreground transition may temporarily have no GUI-thread info.
        pass
    return 0


def _foreground_dialog_event_root(obj, allow_provider=False):
    """Recognize live dialog input without trusting the cached NVDA focus."""
    try:
        root = int(_root_window_handle(obj) or 0)
        if not root:
            return 0
        if _window_class_name(root) == "#32770":
            return root if _active_standard_dialog_hwnd() == root else 0
        if (allow_provider and int(winUser.getForegroundWindow() or 0) == root
                and _native_nvda_dialog_handling_active(root)):
            return root
    except Exception:
        pass
    return 0


def _yield_native_dialog_focus(root):
    """Retire custom presentation callbacks without setting dialog focus."""
    global _last_observed_foreground_hwnd, _last_native_dialog_root
    _last_observed_foreground_hwnd = _last_native_dialog_root = root
    _yield_native_menu_focus_speech("native dialog")
    if _startup_focus_restore_pending:
        _cancel_startup_focus_restore("native dialog")
    elif _startup_speech_guard_active():
        _finish_startup_speech_guard(
            int(_startup_speech_guard_generation or 0), "native dialog"
        )


def _visible_dialogs_for_pid(pid):
    pid = int(pid or 0)
    if not pid:
        return []
    result = []
    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    @WNDENUMPROC
    def enum_proc(hwnd, _lparam):
        try:
            hwnd = int(hwnd or 0)
            if int(_window_process_id(hwnd) or 0) != pid:
                return True
            if not _window_is_dialog_like(hwnd):
                return True
            # EnumWindows already yields top-level windows in Z order.
            result.append(hwnd)
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(enum_proc, 0)
    except Exception:
        return result
    return result



def _visible_top_level_windows():
    """Return visible top-level HWNDs in current Z order, across processes."""
    result = []
    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    @WNDENUMPROC
    def enum_proc(hwnd, _lparam):
        try:
            hwnd = int(hwnd or 0)
            if hwnd and user32.IsWindowVisible(hwnd):
                result.append(hwnd)
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(enum_proc, 0)
    except Exception:
        pass
    return result


def _dialog_control_text(hwnd):
    """Read standard Win32 child text across process boundaries safely."""
    hwnd = int(hwnd or 0)
    if not hwnd:
        return ""
    value = _window_text(hwnd)
    if value:
        return value
    try:
        user32 = ctypes.windll.user32
        WM_GETTEXT = 0x000D
        WM_GETTEXTLENGTH = 0x000E
        SMTO_BLOCK = 0x0001
        SMTO_ABORTIFHUNG = 0x0002
        flags = SMTO_BLOCK | SMTO_ABORTIFHUNG
        result = ctypes.c_size_t(0)
        ok = user32.SendMessageTimeoutW(
            hwnd, WM_GETTEXTLENGTH, 0, 0, flags, 60, ctypes.byref(result)
        )
        if not ok:
            return ""
        length = min(int(result.value or 0), 4095)
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        copied = ctypes.c_size_t(0)
        ok = user32.SendMessageTimeoutW(
            hwnd, WM_GETTEXT, length + 1, ctypes.byref(buffer),
            flags, 60, ctypes.byref(copied),
        )
        if not ok:
            return ""
        return buffer.value.strip()
    except Exception:
        return ""


def _dialog_surface_items(hwnd):
    """Snapshot visible text-bearing Win32 descendants of one dialog.

    This is native HWND enumeration only. It is intentionally bounded and does
    not walk an accessibility tree, so it is safe for generic same-window wizard
    page detection.
    """
    hwnd = int(hwnd or 0)
    if not hwnd or not _window_exists(hwnd):
        return []
    result = []
    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    @WNDENUMPROC
    def enum_proc(child, _lparam):
        try:
            child = int(child or 0)
            if not child or not user32.IsWindowVisible(child):
                return True
            value = " ".join((_dialog_control_text(child) or "").replace("\r", " ").replace("\n", " ").split())
            if not value:
                return True
            rect = wintypes.RECT()
            if user32.GetWindowRect(child, ctypes.byref(rect)):
                top, left = int(rect.top), int(rect.left)
            else:
                top, left = 0, 0
            result.append((top, left, child, _window_class_name(child), value[:800]))
        except Exception:
            pass
        return True

    try:
        user32.EnumChildWindows(hwnd, enum_proc, 0)
    except Exception:
        return []
    result.sort(key=lambda item: (item[0], item[1], item[2]))
    return result


def _dialog_surface_signature(hwnd):
    return tuple((item[3], item[4]) for item in _dialog_surface_items(hwnd))


def _dialog_page_content_sequence(hwnd, focus_obj=None):
    """Build bounded page-content + focused-control speech for a same-HWND page."""
    title_norm = " ".join((_window_text(hwnd) or "").split()).casefold()
    content = []
    seen = set()
    total_chars = 0
    content_classes = {
        "static", "syslink", "richedit20w", "richedit20a",
        "richedit50w", "richedit50a", "richeditd2dpt",
    }
    for _top, _left, _child, cls, value in _dialog_surface_items(hwnd):
        if cls not in content_classes and not cls.startswith("richedit"):
            continue
        normalized = " ".join(value.split())
        key = normalized.casefold()
        if not normalized or key == title_norm or key in seen:
            continue
        if total_chars + len(normalized) > MODAL_PAGE_CONTENT_MAX_CHARS:
            break
        seen.add(key)
        content.append(normalized)
        total_chars += len(normalized)
        if len(content) >= MODAL_PAGE_CONTENT_MAX_ITEMS:
            break

    if focus_obj is None:
        try:
            focus_obj = api.getFocusObject()
        except Exception:
            focus_obj = None
    focus_sequence = []
    try:
        if focus_obj is not None and int(_root_window_handle(focus_obj) or 0) == int(hwnd or 0):
            prepared, focus_sequence, _source = _build_focus_sequence_from_object(focus_obj)
            if not prepared:
                focus_sequence = []
    except Exception:
        focus_sequence = []

    if focus_sequence:
        focus_plain = [" ".join(str(v or "").split()).casefold() for v in _plain_strings(focus_sequence)]
        content = [item for item in content if " ".join(item.split()).casefold() not in focus_plain]
    return list(content) + list(focus_sequence)


def _speak_same_window_dialog_page(generation, hwnd, focus_obj, reason):
    sequence = _dialog_page_content_sequence(hwnd, focus_obj)
    if not sequence:
        try:
            if focus_obj is not None:
                prepared, sequence, _source = _build_focus_sequence_from_object(focus_obj)
                if not prepared:
                    sequence = []
        except Exception:
            sequence = []
    if sequence and _orig_speak is not None:
        log.info(
            "Same-window dialog page spoken: generation=%s hwnd=%s reason=%s speech=%r",
            generation, hwnd, reason, _plain_strings(sequence),
        )
        _orig_speak(sequence)


def _window_owner_chain_contains(hwnd, ancestor_hwnd):
    hwnd = int(hwnd or 0)
    ancestor_hwnd = int(ancestor_hwnd or 0)
    if not hwnd or not ancestor_hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        current = hwnd
        for _ in range(8):
            current = int(user32.GetWindow(current, 4) or 0)  # GW_OWNER
            if not current:
                return False
            if current == ancestor_hwnd:
                return True
    except Exception:
        pass
    return False


def _process_is_alive(pid):
    """Return True/False for process liveness, or None if it can't be queried."""
    pid = int(pid or 0)
    if not pid:
        return False
    PROCESS_QUERY_LIMITED_INFORMATION_LOCAL = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32
    handle = None
    try:
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION_LOCAL,
            False,
            pid,
        )
        if not handle:
            return None

        exit_code = wintypes.DWORD()
        kernel32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return None
        return int(exit_code.value) == STILL_ACTIVE
    except Exception:
        return None
    finally:
        if handle:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass


def _modal_followup_watch_active():
    return _modal_followup_state is not None


def _finish_modal_followup_watch(generation, reason, announce_current=False):
    global _modal_followup_state
    state = _modal_followup_state
    if state is None or int(state.get("generation", 0)) != int(generation or 0):
        return
    _modal_followup_state = None
    log.info(
        "Nested modal follow-up watch ended: generation=%s reason=%s",
        generation,
        reason,
    )
    if announce_current:
        try:
            hwnd = int(winUser.getForegroundWindow() or 0)
        except Exception:
            hwnd = 0

        old_hwnd = int(state.get("old_hwnd", 0) or 0)
        if hwnd and old_hwnd and hwnd == old_hwnd:
            log.info(
                "Nested modal timeout kept same dialog; no post-modal "
                "re-announcement: generation=%s hwnd=%s title=%r",
                generation,
                hwnd,
                _window_text(hwnd),
            )
            return

        if hwnd and _window_focus_target_is_eligible(hwnd):
            # Returning from a child dialog to the already-existing owner is a
            # focus restoration, not a fresh window activation. Repeating the
            # owner's caption here is the close-side half of the title/dialog
            # chatter. Keep the ordinary transaction as the sole speech owner,
            # but tell it to announce only the restored focus hierarchy.
            owner_hwnd = int(state.get("origin_owner_hwnd", 0) or 0)
            origin_pid = int(state.get("pid", 0) or 0)
            initial_top_levels = set(state.get("initial_top_levels", ()) or ())
            returned_pid = int(_window_process_id(hwnd) or 0)
            returning_to_existing_owner = bool(
                (owner_hwnd and hwnd == owner_hwnd)
                or (
                    hwnd in initial_top_levels
                    and origin_pid
                    and returned_pid == origin_pid
                )
            )
            _start_window_focus_transaction(
                hwnd,
                "post-modal owner focus" if returning_to_existing_owner else "post-modal foreground",
                announce_title=not returning_to_existing_owner,
            )


def _claim_modal_followup(generation, hwnd, attempt=0):
    hwnd = int(hwnd or 0)
    try:
        actual = int(winUser.getForegroundWindow() or 0)
    except Exception:
        actual = 0
    if actual != hwnd:
        if attempt < 6 and _window_exists(hwnd):
            core.callLater(40, _claim_modal_followup, generation, hwnd, attempt + 1)
        return

    started = False
    state = _window_focus_state
    if state is None or int(state.get("target_hwnd", 0) or 0) != hwnd:
        started = bool(_start_window_focus_transaction(hwnd, "popup-chain follow-up"))
    else:
        started = True

    # Give NVDA a bounded chance to see the dialog's real default control.
    focus_obj = None
    try:
        focus_obj, _source = _resolve_startup_focus_object(hwnd)
        if focus_obj is not None and _focus_belongs_to_window(focus_obj, hwnd):
            _set_nvda_foreground_from_focus(focus_obj, hwnd)
            api.setFocusObject(focus_obj)
    except Exception:
        log.debugWarning("Unable to synchronize popup-chain focus", exc_info=True)

    modal_state = _modal_followup_state
    retained_modal_guard = bool(
        modal_state is not None
        and int(modal_state.get("generation", 0) or 0) == int(generation or 0)
        and int(modal_state.get("claimed_target_hwnd", 0) or 0) == hwnd
    )

    # Some modern popup surfaces have no usable Win32 title. Ordinary window
    # focus transactions intentionally reject those, but a popup we just
    # observed should still announce its page/focused control rather than stay
    # silent. Keep the old modal guard active until this fallback itself speaks.
    if not started:
        sequence = _dialog_page_content_sequence(hwnd, focus_obj)
        if sequence and _orig_speak is not None:
            log.info(
                "Titleless popup-chain focus spoken: generation=%s hwnd=%s speech=%r",
                generation, hwnd, _plain_strings(sequence),
            )
            _orig_speak(sequence)
        if retained_modal_guard:
            _finish_modal_followup_watch(
                generation,
                "titleless popup content fallback claimed speech",
                announce_current=False,
            )
    elif retained_modal_guard:
        _finish_modal_followup_watch(
            generation,
            "delayed popup transaction claimed speech",
            announce_current=False,
        )


def _poll_modal_followup(generation, attempt=0):
    state = _modal_followup_state
    if state is None or int(state.get("generation", 0)) != int(generation or 0):
        return

    pid = int(state.get("pid", 0) or 0)
    old_hwnd = int(state.get("old_hwnd", 0) or 0)
    initial_dialogs = set(state.get("initial_dialogs", ()) or ())
    initial_top_levels = set(state.get("initial_top_levels", ()) or ())

    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0

    # First preserve the original same-process behavior: a newly-created native
    # dialog can appear before it becomes foreground.
    candidates = [
        hwnd for hwnd in _visible_dialogs_for_pid(pid)
        if hwnd != old_hwnd and hwnd not in initial_dialogs
    ]

    # Then generalize to cross-process popup chains. Windows may launch a child
    # surface in OpenWith.exe, ShellExperienceHost, ApplicationFrameHost, etc.
    # Treat a newly-visible foreground top-level window as the result of the
    # activation even when its PID/class differs from the originating dialog.
    if (
        foreground
        and foreground != old_hwnd
        and foreground not in initial_top_levels
        and _window_focus_target_is_eligible(foreground)
    ):
        candidates.insert(0, foreground)

    # A newly-created owned dialog may briefly exist before foreground catches
    # up. Accept cross-process background candidates only when the native owner
    # chain explicitly points back to the originating popup.
    for hwnd in _visible_top_level_windows():
        if hwnd == old_hwnd or hwnd in initial_top_levels or hwnd in candidates:
            continue
        if not _window_is_dialog_like(hwnd):
            continue
        if _window_owner_chain_contains(hwnd, old_hwnd):
            candidates.append(hwnd)

    if candidates:
        hwnd = int(candidates[0])
        candidate_pid = int(_window_process_id(hwnd) or 0)
        # Keep the old modal guard alive while the new popup is activated, then
        # arm its deterministic window/dialog transaction *before* releasing the
        # guard. Older builds released the guard first and waited 35 ms before
        # claiming the child; native NVDA dialog/title speech could escape during
        # that ownership gap and then be followed by our own presentation.
        try:
            user32 = ctypes.windll.user32
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)
            if int(winUser.getForegroundWindow() or 0) != hwnd:
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
        except Exception:
            log.debugWarning("Unable to activate popup-chain dialog", exc_info=True)

        started = bool(_start_window_focus_transaction(hwnd, "popup-chain follow-up"))
        state["claimed_target_hwnd"] = hwnd
        if started:
            _finish_modal_followup_watch(
                generation,
                "new popup/dialog found; ownership transferred atomically",
                announce_current=False,
            )
        else:
            # A titleless modern popup cannot start the ordinary title-based
            # transaction yet. Keep the modal guard alive through the claim delay
            # so native speech still cannot leak before the content fallback owns it.
            state["claimed_titleless_pending"] = True
        log.info(
            "Popup-chain follow-up claimed: generation=%s oldHwnd=%s oldPid=%s "
            "newHwnd=%s newPid=%s class=%r title=%r deterministicStarted=%s",
            generation, old_hwnd, pid, hwnd, candidate_pid,
            _window_class_name(hwnd), _window_text(hwnd), started,
        )
        core.callLater(
            MODAL_FOLLOWUP_CLAIM_DELAY_MS,
            _claim_modal_followup,
            generation,
            hwnd,
        )
        return

    old_dialog_alive = bool(old_hwnd and _window_is_dialog_like(old_hwnd))

    # Same top-level HWND, different wizard/property page. Compare the native
    # visible child-text surface captured before activation with the settled
    # surface now. This is generic Win32 detection and is not NSIS-specific.
    if old_dialog_alive and foreground == old_hwnd:
        initial_surface = tuple(state.get("initial_surface_signature", ()) or ())
        current_surface = _dialog_surface_signature(old_hwnd)
        if current_surface and current_surface != initial_surface:
            now = time.monotonic()
            previous = state.get("same_surface_candidate")
            if previous != current_surface:
                state["same_surface_candidate"] = current_surface
                state["same_surface_candidate_at"] = now
            else:
                stable_at = float(state.get("same_surface_candidate_at", 0.0) or 0.0)
                if stable_at and (now - stable_at) * 1000.0 >= MODAL_SAME_WINDOW_PAGE_STABLE_MS:
                    focus_obj = state.get("same_dialog_focus_obj")
                    if focus_obj is None:
                        try:
                            focus_obj = api.getFocusObject()
                        except Exception:
                            focus_obj = None
                    _finish_modal_followup_watch(
                        generation,
                        "same-window dialog page changed",
                        announce_current=False,
                    )
                    _speak_same_window_dialog_page(
                        generation, old_hwnd, focus_obj, "surface changed"
                    )
                    return
        else:
            state["same_surface_candidate"] = None
            state["same_surface_candidate_at"] = 0.0

        focus_seen_at = float(state.get("same_dialog_focus_seen_at", 0.0) or 0.0)
        if focus_seen_at and (time.monotonic() - focus_seen_at) * 1000.0 >= MODAL_SAME_WINDOW_FOCUS_FALLBACK_MS:
            focus_obj = state.get("same_dialog_focus_obj")
            _finish_modal_followup_watch(
                generation,
                "same-dialog focus changed without page replacement",
                announce_current=False,
            )
            _speak_same_window_dialog_page(
                generation, old_hwnd, focus_obj, "focus-only fallback"
            )
            return

    foreground_returned = bool(
        foreground
        and foreground != old_hwnd
        and _window_focus_target_is_eligible(foreground)
    )

    process_alive = _process_is_alive(pid)
    if process_alive is False and foreground_returned:
        log.info(
            "Popup-chain origin process exited; releasing returned foreground "
            "immediately: generation=%s oldHwnd=%s pid=%s foreground=%s title=%r",
            generation, old_hwnd, pid, foreground, _window_text(foreground),
        )
        _finish_modal_followup_watch(
            generation,
            "origin process exited",
            announce_current=True,
        )
        return

    if not old_dialog_alive and foreground_returned:
        now = time.monotonic()
        return_hwnd = int(state.get("return_hwnd", 0) or 0)
        if return_hwnd != foreground:
            state["return_hwnd"] = foreground
            state["return_started_at"] = now
            log.info(
                "Popup-chain returned-foreground grace started: "
                "generation=%s oldHwnd=%s foreground=%s title=%r graceMs=%s",
                generation, old_hwnd, foreground, _window_text(foreground),
                MODAL_RETURN_STABILIZE_MS,
            )
        else:
            started = float(state.get("return_started_at", 0.0) or 0.0)
            elapsed_ms = int(max(0.0, now - started) * 1000)
            if started and elapsed_ms >= MODAL_RETURN_STABILIZE_MS:
                log.info(
                    "Popup-chain returned foreground stabilized: "
                    "generation=%s foreground=%s title=%r elapsedMs=%s",
                    generation, foreground, _window_text(foreground), elapsed_ms,
                )
                _finish_modal_followup_watch(
                    generation,
                    "returned foreground stable",
                    announce_current=True,
                )
                return
    else:
        state.pop("return_hwnd", None)
        state.pop("return_started_at", None)

    if attempt < MODAL_FOLLOWUP_MAX_ATTEMPTS:
        core.callLater(
            MODAL_FOLLOWUP_RETRY_MS,
            _poll_modal_followup,
            generation,
            attempt + 1,
        )
        return

    _finish_modal_followup_watch(
        generation,
        "timeout",
        announce_current=True,
    )


def _dialog_activation_keys(gesture):
    """Return normalized activation keys, excluding Space typed into an editor."""
    keys = _normalized_gesture_keys(gesture)
    if keys != frozenset({"space"}):
        return keys
    try:
        obj = api.getFocusObject()
        role = getattr(obj, "role", None) if obj is not None else None
        Role = getattr(controlTypes, "Role", None)
        activating_roles = {
            getattr(Role, name, None)
            for name in ("BUTTON", "CHECKBOX", "RADIOBUTTON", "TOGGLEBUTTON", "SWITCH")
        }
        activating_roles.discard(None)
        if role in activating_roles:
            return keys
    except Exception:
        pass
    return frozenset()



def _dialog_enter_is_navigation_item(gesture):
    """True when Enter is navigating an item inside an existing dialog.

    This runs from the keyboard hook thread, so it must not query COM-backed
    properties such as obj.role. Use only the already-created Python object's
    class/MRO names to recognize list/tree items.
    """
    keys = _normalized_gesture_keys(gesture)
    if keys not in {
        frozenset({"enter"}),
        frozenset({"numpadenter"}),
    }:
        return False

    try:
        obj = api.getFocusObject()
    except Exception:
        obj = None
    if obj is None:
        return False

    try:
        mro_names = " ".join(
            getattr(cls, "__name__", "")
            for cls in type(obj).__mro__
        ).casefold()
    except Exception:
        mro_names = type(obj).__name__.casefold()

    is_navigation_item = (
        "listitem" in mro_names
        or "treeviewitem" in mro_names
        or "treeitem" in mro_names
    )
    if not is_navigation_item:
        return False

    try:
        hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        hwnd = 0
    if not hwnd or not _window_is_dialog_like(hwnd):
        return False

    log.info(
        "Skipped nested modal watch for in-dialog navigation: "
        "hwnd=%s title=%r objectClass=%s object=%s",
        hwnd,
        _window_text(hwnd),
        type(obj).__name__,
        _focus_object_summary(obj),
    )
    return True



def _dialog_space_is_state_toggle(gesture):
    """True when Space changes an in-dialog control state, not a modal surface.

    A checkbox/radio/toggle/switch activation is self-contained in the current
    dialog. Arming the nested-modal guard for these controls suppresses NVDA's
    native ``checked``/``not checked`` state announcement and can also swallow
    the next Tab focus before the guard times out.
    """
    if _normalized_gesture_keys(gesture) != frozenset({"space"}):
        return False
    try:
        obj = api.getFocusObject()
        role = getattr(obj, "role", None) if obj is not None else None
        Role = getattr(controlTypes, "Role", None)
        toggle_roles = {
            getattr(Role, name, None)
            for name in ("CHECKBOX", "RADIOBUTTON", "TOGGLEBUTTON", "SWITCH")
        }
        toggle_roles.discard(None)
        if role in toggle_roles:
            try:
                hwnd = int(winUser.getForegroundWindow() or 0)
            except Exception:
                hwnd = 0
            log.info(
                "Skipped nested modal watch for in-dialog state toggle: "
                "hwnd=%s title=%r object=%s",
                hwnd,
                _window_text(hwnd) if hwnd else "",
                _focus_object_summary(obj),
            )
            return True
    except Exception:
        pass
    return False


def _arm_modal_followup_watch(gesture):
    global _modal_followup_generation, _modal_followup_state
    if NATIVE_NVDA_DIALOG_HANDLING:
        return False
    raw_keys = _normalized_gesture_keys(gesture)
    close_keys = {
        frozenset({"escape"}),
        frozenset({"alt", "f4"}),
    }
    keys = raw_keys if raw_keys in close_keys else _dialog_activation_keys(gesture)
    if keys not in {
        frozenset({"enter"}),
        frozenset({"numpadenter"}),
        frozenset({"space"}),
        frozenset({"escape"}),
        frozenset({"alt", "f4"}),
    }:
        return False

    # State toggles stay inside the current dialog. Let NVDA announce the
    # changed state natively; there is no child-dialog handoff to protect.
    if _dialog_space_is_state_toggle(gesture):
        return False

    # Enter on a folder/list/tree item navigates within a common Open/Save
    # dialog. The top-level dialog HWND remains the same, so treating this as a
    # nested-modal action creates a fake close/reopen cycle and ~1.5 s lag.
    if _dialog_enter_is_navigation_item(gesture):
        return False
    try:
        hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        hwnd = 0
    if not _window_is_dialog_like(hwnd):
        return False
    pid = int(_window_process_id(hwnd) or 0)
    if not pid:
        return False
    _modal_followup_generation += 1
    generation = _modal_followup_generation
    try:
        origin_focus_obj = api.getFocusObject()
    except Exception:
        origin_focus_obj = None
    try:
        origin_owner_hwnd = int(ctypes.windll.user32.GetWindow(hwnd, 4) or 0)  # GW_OWNER
    except Exception:
        origin_owner_hwnd = 0
    _modal_followup_state = {
        "generation": generation,
        "old_hwnd": hwnd,
        "pid": pid,
        "initial_dialogs": tuple(_visible_dialogs_for_pid(pid)),
        "initial_top_levels": tuple(_visible_top_level_windows()),
        "initial_surface_signature": _dialog_surface_signature(hwnd),
        "started_at": time.monotonic(),
        "origin_focus_obj": origin_focus_obj,
        "origin_owner_hwnd": origin_owner_hwnd,
        "same_dialog_focus_obj": None,
        "same_dialog_focus_seen_at": 0.0,
        "same_surface_candidate": None,
        "same_surface_candidate_at": 0.0,
    }
    log.info(
        "Nested modal follow-up watch armed: generation=%s hwnd=%s pid=%s title=%r",
        generation,
        hwnd,
        pid,
        _window_text(hwnd),
    )
    core.callLater(MODAL_FOLLOWUP_RETRY_MS, _poll_modal_followup, generation, 0)
    return True




def _nvda_find_handoff_active():
    return _nvda_find_state is not None


def _is_nvda_find_gesture(gesture):
    """Recognize NVDA's global Find command without depending on an app."""
    keys = _normalized_gesture_keys(gesture)
    return keys in {
        frozenset({"nvda", "control", "f"}),
        # Some input backends expose the configured NVDA modifier by its
        # physical key rather than the canonical "NVDA" token.
        frozenset({"insert", "control", "f"}),
        frozenset({"numpadinsert", "control", "f"}),
        frozenset({"capslock", "control", "f"}),
    }


def _finish_nvda_find_handoff(generation, reason, fallback=False):
    global _nvda_find_state
    state = _nvda_find_state
    if state is None or int(state.get("generation", 0)) != int(generation or 0):
        return
    _nvda_find_state = None
    log.info(
        "NVDA Find handoff ended: generation=%s phase=%s reason=%s candidate=%r",
        generation,
        state.get("phase"),
        reason,
        _plain_strings(state.get("candidate") or []),
    )
    if not fallback:
        return
    hwnd = int(state.get("target_hwnd", 0) or state.get("source_hwnd", 0) or 0)
    try:
        current = int(winUser.getForegroundWindow() or 0)
    except Exception:
        current = 0
    if current:
        hwnd = current
    if (
        hwnd
        and _window_focus_target_is_eligible(hwnd)
        and _alt_tab_state is None
        and _window_focus_state is None
        and not _modal_followup_watch_active()
    ):
        _start_window_focus_transaction(hwnd, "NVDA Find fallback")


def _expire_nvda_find_open(generation):
    state = _nvda_find_state
    if state is None or int(state.get("generation", 0)) != int(generation or 0):
        return
    if state.get("phase") == "opening":
        _finish_nvda_find_handoff(generation, "Find dialog did not open")


def _expire_nvda_find_return(generation):
    state = _nvda_find_state
    if state is None or int(state.get("generation", 0)) != int(generation or 0):
        return
    if state.get("phase") == "await_return":
        _finish_nvda_find_handoff(generation, "source document did not return", fallback=True)


def _arm_nvda_find_handoff(gesture):
    """Remember the source top-level window before NVDA opens its Find dialog."""
    global _nvda_find_generation, _nvda_find_state
    if not _is_nvda_find_gesture(gesture):
        return False
    if _nvda_find_state is not None:
        _finish_nvda_find_handoff(
            int(_nvda_find_state.get("generation", 0) or 0),
            "superseded by another NVDA Find",
        )
    try:
        source_hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        source_hwnd = 0
    _nvda_find_generation += 1
    generation = _nvda_find_generation
    _nvda_find_state = {
        "generation": generation,
        "phase": "opening",
        "source_hwnd": source_hwnd,
        "source_pid": int(_window_process_id(source_hwnd) or 0) if source_hwnd else 0,
        "dialog_hwnd": 0,
        "target_hwnd": 0,
        "started_at": time.monotonic(),
        "capture_started_at": 0.0,
        "candidate": [],
        "candidate_score": -1,
        "candidate_at": 0.0,
        "guard_until": 0.0,
    }
    log.info(
        "NVDA Find handoff armed: generation=%s sourceHwnd=%s title=%r",
        generation,
        source_hwnd,
        _window_text(source_hwnd) if source_hwnd else "",
    )
    core.callLater(NVDA_FIND_OPEN_TIMEOUT_MS, _expire_nvda_find_open, generation)
    return True


def _nvda_find_handle_dialog_input(gesture):
    """Mark Find submission/cancel before the NVDA dialog processes the key."""
    state = _nvda_find_state
    if state is None or state.get("phase") != "dialog":
        return None
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0
    dialog_hwnd = int(state.get("dialog_hwnd", 0) or 0)
    if not dialog_hwnd or foreground != dialog_hwnd:
        return None
    keys = _normalized_gesture_keys(gesture)
    generation = int(state.get("generation", 0) or 0)
    if keys in {frozenset({"enter"}), frozenset({"numpadenter"})}:
        state["phase"] = "await_return"
        state["submitted_at"] = time.monotonic()
        log.info(
            "NVDA Find submitted: generation=%s dialogHwnd=%s sourceHwnd=%s",
            generation,
            dialog_hwnd,
            state.get("source_hwnd", 0),
        )
        core.callLater(NVDA_FIND_RETURN_TIMEOUT_MS, _expire_nvda_find_return, generation)
        return "submit"
    if keys == frozenset({"escape"}):
        _finish_nvda_find_handoff(generation, "Find cancelled")
        return "cancel"
    return None


def _nvda_find_on_foreground(hwnd):
    """Observe Find dialog/return foreground transitions; return True if owned."""
    state = _nvda_find_state
    if state is None:
        return False
    hwnd = int(hwnd or 0)
    if not hwnd:
        return False
    generation = int(state.get("generation", 0) or 0)
    phase = state.get("phase")
    source_hwnd = int(state.get("source_hwnd", 0) or 0)
    dialog_hwnd = int(state.get("dialog_hwnd", 0) or 0)

    if phase == "opening":
        if hwnd != source_hwnd and _window_is_dialog_like(hwnd):
            state["dialog_hwnd"] = hwnd
            state["phase"] = "dialog"
            log.info(
                "NVDA Find dialog observed: generation=%s dialogHwnd=%s sourceHwnd=%s title=%r",
                generation,
                hwnd,
                source_hwnd,
                _window_text(hwnd),
            )
        return False

    if phase == "dialog":
        if dialog_hwnd and hwnd != dialog_hwnd:
            _finish_nvda_find_handoff(generation, "Find dialog closed without submission")
        return False

    if phase == "await_return":
        if dialog_hwnd and hwnd == dialog_hwnd:
            return True
        if not _window_focus_target_is_eligible(hwnd):
            return True
        if _window_focus_state is not None:
            _abort_window_focus_for_user_input("NVDA Find return")
        state["target_hwnd"] = hwnd
        state["phase"] = "capturing"
        state["capture_started_at"] = time.monotonic()
        state["candidate"] = []
        state["candidate_score"] = -1
        state["candidate_at"] = 0.0
        log.info(
            "NVDA Find return capture started: generation=%s targetHwnd=%s title=%r",
            generation,
            hwnd,
            _window_text(hwnd),
        )
        core.callLater(NVDA_FIND_RESULT_RETRY_MS, _poll_nvda_find_result, generation)
        return True

    if phase in {"capturing", "delivered"}:
        target = int(state.get("target_hwnd", 0) or 0)
        if target and hwnd == target:
            return True
        _finish_nvda_find_handoff(generation, "foreground changed during Find result")
    return False


def _nvda_find_candidate_score(sequence, target_hwnd):
    """Score native post-Find speech without consulting OS focus identity."""
    frozen = _freeze_focus_speech_sequence(sequence)
    strings = [text.strip() for text in _plain_strings(frozen) if text and text.strip()]
    if not strings:
        return -1, []
    norms = [text.casefold() for text in strings]
    title = _window_focus_title_norm(_window_text(target_hwnd)) if target_hwnd else ""
    structural = {
        "window", "document", "dialog", "main landmark", "form landmark",
        "navigation landmark", "application", "pane", "section",
    }
    # Window/document activation scaffolding is not the Find result.
    if title and _window_focus_title_norm(strings[0]) == title:
        remainder = [item for item in norms[1:] if item not in {"window", "document"}]
        if not remainder:
            return -1, []
    if all(item in structural for item in norms):
        return -1, []
    if len(norms) == 1 and norms[0] in {"pressed", "blank"}:
        return -1, []

    joined = " ".join(strings)
    score = len(joined) + 45 * len(strings)
    semantic_words = {
        "link", "visited", "heading", "button", "edit", "checkbox", "radio button",
        "list item", "tree view item", "table", "cell", "graphic", "separator",
    }
    for item in norms:
        if item in semantic_words:
            score += 90
    return score, frozen


def _handle_nvda_find_speech(sequence):
    """Capture/reject native speech only during the bounded Find return window."""
    state = _nvda_find_state
    if state is None:
        return False
    phase = state.get("phase")
    if phase == "await_return":
        # The Find dialog is closing; do not let its trailing focus/title chatter
        # leak before the source document foreground event is processed.
        log.info(
            "Suppressed transient speech while NVDA Find awaited source return: speech=%r",
            _plain_strings(sequence),
        )
        return True
    if phase == "delivered":
        if time.monotonic() < float(state.get("guard_until", 0.0) or 0.0):
            log.info(
                "Suppressed late native speech during NVDA Find result guard: speech=%r",
                _plain_strings(sequence),
            )
            return True
        _finish_nvda_find_handoff(
            int(state.get("generation", 0) or 0),
            "Find result guard elapsed",
        )
        return False
    if phase != "capturing":
        return False

    target = int(state.get("target_hwnd", 0) or 0)
    score, frozen = _nvda_find_candidate_score(sequence, target)
    if score >= 0:
        now = time.monotonic()
        current_score = int(state.get("candidate_score", -1) or -1)
        # Prefer richer candidates, but permit a later equal-scoring native
        # presentation to replace an earlier transient one.
        if score >= current_score:
            state["candidate"] = list(frozen)
            state["candidate_score"] = score
            state["candidate_at"] = now
            log.info(
                "Captured NVDA Find result candidate: generation=%s score=%s speech=%r",
                state.get("generation"),
                score,
                _plain_strings(frozen),
            )
    else:
        log.info(
            "Suppressed NVDA Find return scaffolding: generation=%s speech=%r",
            state.get("generation"),
            _plain_strings(sequence),
        )
    return True


def _poll_nvda_find_result(generation):
    state = _nvda_find_state
    if state is None or int(state.get("generation", 0)) != int(generation or 0):
        return
    if state.get("phase") != "capturing":
        return
    now = time.monotonic()
    started = float(state.get("capture_started_at", 0.0) or 0.0)
    elapsed_ms = max(0.0, (now - started) * 1000.0)
    candidate = list(state.get("candidate") or [])
    candidate_at = float(state.get("candidate_at", 0.0) or 0.0)
    stable_ms = (now - candidate_at) * 1000.0 if candidate_at else 0.0

    if (
        candidate
        and elapsed_ms >= NVDA_FIND_RESULT_MIN_CAPTURE_MS
        and stable_ms >= NVDA_FIND_RESULT_STABLE_MS
    ):
        try:
            if _orig_cancel_speech is not None:
                _orig_cancel_speech()
        except Exception:
            log.debugWarning("Unable to cancel speech before NVDA Find result", exc_info=True)
        duration_ms = _estimate_alt_tab_speech_ms(candidate)
        state["phase"] = "delivered"
        state["guard_until"] = now + (
            duration_ms + NVDA_FIND_RESULT_POST_SAFETY_MS
        ) / 1000.0
        log.info(
            "NVDA Find result spoken: generation=%s targetHwnd=%s durationMs=%s speech=%r",
            generation,
            state.get("target_hwnd", 0),
            duration_ms,
            _plain_strings(candidate),
        )
        if _orig_speak is not None:
            _orig_speak(candidate)
        core.callLater(
            duration_ms + NVDA_FIND_RESULT_POST_SAFETY_MS,
            _finish_nvda_find_handoff,
            generation,
            "Find result speech guard elapsed",
        )
        return

    if elapsed_ms >= NVDA_FIND_RESULT_HARD_MS:
        _finish_nvda_find_handoff(generation, "no stable Find result speech", fallback=True)
        return
    core.callLater(NVDA_FIND_RESULT_RETRY_MS, _poll_nvda_find_result, generation)


def _cancel_dialog_speech_for_action(gesture):
    """Legacy dialog cancellation hook; native NVDA owns dialogs by default."""
    if NATIVE_NVDA_DIALOG_HANDLING:
        return False
    raw_keys = _normalized_gesture_keys(gesture)
    close_keys = {
        frozenset({"escape"}),
        frozenset({"alt", "f4"}),
    }
    keys = raw_keys if raw_keys in close_keys else _dialog_activation_keys(gesture)
    if keys not in {
        frozenset({"enter"}),
        frozenset({"numpadenter"}),
        frozenset({"space"}),
        frozenset({"escape"}),
        frozenset({"alt", "f4"}),
    }:
        return False
    try:
        hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        hwnd = 0
    if not _window_is_dialog_like(hwnd):
        return False
    try:
        if _orig_cancel_speech is not None:
            # Bypass conceptSphereQuiet's cancellation hook.  The nested-modal
            # watcher intentionally suppresses later native cancelSpeech calls,
            # so this pre-dispatch cancellation must happen before that watcher
            # is armed.
            _orig_cancel_speech()
        else:
            speech.cancelSpeech()
        log.info(
            "Cancelled current speech for explicit dialog action: hwnd=%s gesture=%s",
            hwnd,
            "+".join(sorted(keys)),
        )
    except Exception:
        log.debugWarning("Unable to cancel speech for dialog action", exc_info=True)
    return True


def _resolve_startup_focus_object(target_hwnd):
    """Resolve the deepest currently focused NVDA object inside target_hwnd.

    An opt-in application policy may return a focus object it has independently
    tied to native keyboard focus. This avoids a potentially blocking desktop
    ``objectWithFocus`` query for providers that already expose that proof. Any
    absent, malformed, broad, or wrong-window result falls through to the
    unchanged generic probes.
    """
    policy_started = time.monotonic()
    custom = _focus_policy_call("startup_focus_object", target_hwnd)
    policy_elapsed_ms = int((time.monotonic() - policy_started) * 1000)
    if policy_elapsed_ms >= 250:
        log.info(
            "Slow NVDA startup focus policy: hwnd=%s elapsedMs=%s",
            target_hwnd,
            policy_elapsed_ms,
        )
    try:
        obj, source = custom
    except (TypeError, ValueError):
        obj, source = None, ""
    if (
        obj is not None
        and _focus_belongs_to_window(obj, target_hwnd)
        and not _generic_focus_is_container_only(obj)
    ):
        return obj, str(source or "application policy")

    first = None
    for getter, source in (
        (_get_fresh_operating_system_focus, "operating-system"),
        (lambda: _get_gui_thread_focus_object(target_hwnd), "GUI thread"),
        (lambda: _get_window_active_child_focus_object(target_hwnd), "activeChild"),
    ):
        started = time.monotonic()
        try:
            obj = getter()
        except Exception:
            obj = None
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if elapsed_ms >= 250:
            log.info(
                "Slow NVDA startup focus probe: source=%s hwnd=%s elapsedMs=%s",
                source,
                target_hwnd,
                elapsed_ms,
            )
        if obj is None or not _focus_belongs_to_window(obj, target_hwnd):
            continue
        if first is None:
            first = (obj, source)
        # Preserve the existing source priority, but do not issue lower-priority
        # MSAA provider calls after a meaningful focused control is available.
        if not _generic_focus_is_container_only(obj):
            return obj, source
    return first if first is not None else (None, "unavailable")


def _sync_nvda_to_startup_window(target_hwnd):
    """Synchronize NVDA's foreground/focus caches after OS activation."""
    started = time.monotonic()
    obj, source = _resolve_startup_focus_object(target_hwnd)
    if obj is None:
        return None
    try:
        # Native foreground events normally synchronize this cache before the
        # delayed restore callback. Trust a matching cache instead of walking up
        # as many as 40 provider parents a second time on NVDA's main thread.
        try:
            foreground = api.getForegroundObject()
        except Exception:
            foreground = None
        try:
            foreground_root = int(_root_window_handle(foreground) or 0)
        except Exception:
            foreground_root = 0
        foreground_reused = bool(
            foreground_root
            and foreground_root == int(target_hwnd or 0)
        )
        if not foreground_reused:
            _set_nvda_foreground_from_focus(obj, target_hwnd)

        # An application policy can return the exact object NVDA received from
        # the native focus event. Re-setting that same object rebuilds NVDA's
        # ancestor cache for no state change. Likewise, do not regenerate and
        # persist the coordinator's speech/context record when it already owns
        # this identical object; either cache mismatch retains the old work.
        try:
            focus_reused = api.getFocusObject() is obj
        except Exception:
            focus_reused = False
        if not focus_reused:
            api.setFocusObject(obj)
        # BEGIN EDITOR_SELECTION_INIT_20261012
        # A provider-created edit object has not received event_gainFocus.
        # Adopt its selection state without replaying native focus speech.
        from NVDAObjects.behaviors import EditableTextWithAutoSelectDetection
        if (
            isinstance(obj, EditableTextWithAutoSelectDetection)
            and not getattr(obj, "_autoSelectDetectionEnabled", False)
        ):
            obj.initAutoSelectDetection()
        # END EDITOR_SELECTION_INIT_20261012
        record = _last_usable_focus_by_window.get(int(target_hwnd or 0)) or {}
        focus_record_reused = record.get("obj") is obj
        if not focus_record_reused:
            _remember_usable_focus_object(obj, source="NVDA startup restore")
        elapsed_ms = int((time.monotonic() - started) * 1000)
        log.info(
            "NVDA startup focus synchronized: hwnd=%s source=%s foreground=%s "
            "focus=%s cache=%s elapsedMs=%s object=%s",
            target_hwnd,
            source,
            "reused" if foreground_reused else "rebuilt",
            "reused" if focus_reused else "set",
            "reused" if focus_record_reused else "refreshed",
            elapsed_ms,
            _focus_object_summary(obj),
        )
        # Return the validated object so startup snapshot construction can reuse
        # it. Existing Log Viewer and Alt+F4 callers rely only on truthiness.
        return obj
    except Exception:
        log.debugWarning("Unable to synchronize NVDA startup focus", exc_info=True)
        return None


def _restore_startup_desktop_focus():
    """Fallback to the Explorer desktop when no application window is available."""
    try:
        shell_hwnd = int(ctypes.windll.user32.GetShellWindow() or 0)
    except Exception:
        shell_hwnd = 0
    if shell_hwnd:
        try:
            ctypes.windll.user32.SetForegroundWindow(shell_hwnd)
        except Exception:
            pass
    try:
        desktop = api.getDesktopObject()
        obj = desktop.objectWithFocus() if desktop is not None else None
        if obj is None and desktop is not None:
            obj = desktop.objectInForeground()
        if obj is not None:
            try:
                api.setForegroundObject(obj)
            except Exception:
                pass
            try:
                api.setFocusObject(_descend_to_real_focus(obj))
            except Exception:
                pass
        log.info("NVDA startup focus fallback selected the desktop")
        return obj
    except Exception:
        log.debugWarning("Unable to restore NVDA startup focus to desktop", exc_info=True)
        return None


def _restore_startup_focus(generation, target_hwnd, source, attempt=0):
    """Reclaim the application that owned foreground focus before NVDA restarted."""
    if _foreground_application_owns_focus_speech():
        _yield_application_focus_speech()
        return False
    global _startup_focus_restore_pending, _last_real_foreground_hwnd
    if generation != _startup_focus_restore_generation or not _startup_focus_restore_pending:
        return

    # If a genuine application already owns the foreground now (for example the
    # user switched windows while NVDA was loading), respect it rather than
    # stealing focus back to the persisted target.
    try:
        current = int(winUser.getForegroundWindow() or 0)
    except Exception:
        current = 0
    if _startup_focus_target_is_eligible(current) and current != int(target_hwnd or 0):
        target_hwnd = current
        source = "current foreground"

    target_hwnd = int(target_hwnd or 0)
    if not _startup_focus_target_is_eligible(target_hwnd):
        # Do not guess another application from Z-order. In particular, a
        # minimized persisted target or a transient shell surface means the
        # safest deterministic destination is the Desktop.
        target_hwnd = 0
        source = "desktop fallback"

    if not target_hwnd:
        _restore_startup_desktop_focus()
        _startup_focus_restore_pending = False
        _speak_startup_focus_snapshot(generation, 0, "desktop fallback")
        return

    user32 = ctypes.windll.user32
    try:
        # target_hwnd is guaranteed non-minimized by
        # _startup_focus_target_is_eligible; never call SW_RESTORE here.
        user32.BringWindowToTop(target_hwnd)
        user32.SetForegroundWindow(target_hwnd)
    except Exception:
        log.debugWarning("Unable to activate saved startup foreground", exc_info=True)

    try:
        actual = int(winUser.getForegroundWindow() or 0)
    except Exception:
        actual = 0
    if actual != target_hwnd:
        if attempt < STARTUP_FOCUS_MAX_ATTEMPTS:
            core.callLater(
                STARTUP_FOCUS_RETRY_MS,
                _restore_startup_focus,
                generation,
                target_hwnd,
                source,
                attempt + 1,
            )
            return
        # Do not substitute an arbitrary Z-order window after a failed
        # activation. Preserve the user's window states and go to Desktop.
        _restore_startup_desktop_focus()
        _startup_focus_restore_pending = False
        _speak_startup_focus_snapshot(generation, 0, "desktop fallback after activation failure")
        return

    _last_real_foreground_hwnd = target_hwnd
    synchronized_obj = _sync_nvda_to_startup_window(target_hwnd)
    if synchronized_obj is None and attempt < STARTUP_FOCUS_MAX_ATTEMPTS:
        core.callLater(
            STARTUP_FOCUS_RETRY_MS,
            _restore_startup_focus,
            generation,
            target_hwnd,
            source,
            attempt + 1,
        )
        return

    _startup_focus_restore_pending = False
    log.info(
        "NVDA startup foreground restored: hwnd=%s source=%s title=%r",
        target_hwnd,
        source,
        _window_text(target_hwnd),
    )
    _speak_startup_focus_snapshot(
        generation,
        target_hwnd,
        "startup restore completed",
        synchronized_obj=synchronized_obj,
    )


def _schedule_startup_focus_restore():
    if _foreground_application_owns_focus_speech():
        _yield_application_focus_speech()
        return False
    global _startup_focus_restore_generation, _startup_focus_restore_pending
    current = 0
    try:
        current = int(winUser.getForegroundWindow() or 0)
    except Exception:
        pass

    if _startup_focus_target_is_eligible(current):
        target = current
        source = "current foreground"
    else:
        target = int((_startup_focus_record or {}).get("hwnd", 0) or 0)
        source = "persisted foreground"
        if not _startup_focus_target_is_eligible(target):
            # No arbitrary Z-order guessing at startup. If the persisted
            # application is minimized, gone, or a Windows shell helper, leave
            # the user on the Desktop.
            target = 0
            source = "desktop fallback"

    _startup_focus_restore_generation += 1
    generation = _startup_focus_restore_generation
    _startup_focus_restore_pending = True
    _arm_startup_speech_guard(generation, target)
    core.callLater(
        STARTUP_FOCUS_RESTORE_DELAY_MS,
        _restore_startup_focus,
        generation,
        target,
        source,
        0,
    )
    log.info(
        "Scheduled NVDA startup focus restore: generation=%s target=%s source=%s title=%r",
        generation,
        target,
        source,
        _window_text(target) if target else "",
    )


def _cancel_startup_focus_restore(reason):
    global _startup_focus_restore_generation, _startup_focus_restore_pending
    if not _startup_focus_restore_pending:
        return
    generation = int(_startup_focus_restore_generation or 0)
    _startup_focus_restore_generation += 1
    _startup_focus_restore_pending = False
    _finish_startup_speech_guard(generation, "cancelled: " + reason)
    log.info("Cancelled NVDA startup focus restore: reason=%s", reason)


def _get_window_active_child_focus_object(target_hwnd):
    """Follow the target window's own accFocus/activeChild chain.

    Unlike descendant enumeration, activeChild is a direct provider query at
    each level and is bounded to the same shallow focus chain NVDA itself uses.
    This can recover the remembered focus of an inactive/just-restored window
    even when Windows emits no fresh gainFocus event.
    """
    if not target_hwnd:
        return None
    try:
        import NVDAObjects.IAccessible as iaObjects
    except Exception:
        return None

    for object_id in (winUser.OBJID_CLIENT, winUser.OBJID_WINDOW):
        try:
            obj = iaObjects.getNVDAObjectFromEvent(
                int(target_hwnd),
                object_id,
                winUser.CHILDID_SELF,
            )
        except Exception:
            obj = None
        if obj is None:
            continue
        deep = _descend_to_real_focus(obj)
        if (
            deep is not None
            and deep is not obj
            and _focus_belongs_to_window(deep, target_hwnd)
            and _restore_object_is_meaningful(deep)
        ):
            return deep
    return None


def _get_gui_thread_focus_object(target_hwnd):
    """Resolve the target GUI thread's focused child HWND without tree walking.

    Query the restored window's own GUI thread first. Passing thread id 0 asks
    only about the current foreground thread and can miss Chromium/Explorer
    focus hosted by a different input queue.
    """
    target_hwnd = int(target_hwnd or 0)
    if not target_hwnd:
        return None

    thread_ids = []
    try:
        pid = ctypes.c_ulong(0)
        thread_id = int(
            ctypes.windll.user32.GetWindowThreadProcessId(
                target_hwnd,
                ctypes.byref(pid),
            )
            or 0
        )
        if thread_id:
            thread_ids.append(thread_id)
    except Exception:
        pass
    # Keep the foreground-thread query as a cheap compatibility fallback.
    thread_ids.append(0)

    focus_hwnds = []
    for thread_id in thread_ids:
        try:
            info = winUser.getGUIThreadInfo(thread_id)
        except Exception:
            continue
        for attr in ("hwndFocus", "hwndCaret", "hwndActive"):
            try:
                hwnd = int(getattr(info, attr, 0) or 0)
            except Exception:
                hwnd = 0
            if hwnd and hwnd not in focus_hwnds:
                focus_hwnds.append(hwnd)

    try:
        import NVDAObjects.IAccessible as iaObjects
    except Exception:
        return None

    best = None
    best_score = -10000
    for focus_hwnd in focus_hwnds:
        try:
            root = int(ctypes.windll.user32.GetAncestor(focus_hwnd, 2) or focus_hwnd)
        except Exception:
            root = focus_hwnd
        if root != target_hwnd:
            continue
        for object_id in (winUser.OBJID_CLIENT, winUser.OBJID_WINDOW):
            try:
                obj = iaObjects.getNVDAObjectFromEvent(
                    focus_hwnd,
                    object_id,
                    winUser.CHILDID_SELF,
                )
            except Exception:
                obj = None
            obj = _descend_to_real_focus(obj)
            if (
                obj is None
                or not _focus_belongs_to_window(obj, target_hwnd)
                or not _restore_object_is_meaningful(obj)
            ):
                continue
            score = _restore_candidate_score(obj, target_hwnd, 2450)
            if score > best_score:
                best = obj
                best_score = score
    return best



def _get_last_focused_uia_object(target_hwnd):
    """Use NVDA's last raw UIA focus element only where it is actually needed.

    ``UIAHandler.lastFocusedUIAElement`` is valuable for Chromium/WebView
    controls whose public NVDA focus cache can lag behind a focus transition.
    However, ``getNearestWindowHandle`` may synchronously walk a stale UIA
    provider. If that happens on NVDA's main thread it can block the entire
    screen reader for many seconds.

    Do not touch that raw UIA element for ordinary Win32/IAccessible windows.
    In particular, NVDA's own wxWidgets Log Viewer (wxWindowNR) exposes its
    focused RICHEDIT50W through the normal activeChild / GUI-thread sources
    above, so a raw UIA ancestry walk is both unnecessary and unsafe there.
    """
    target_hwnd = int(target_hwnd or 0)
    if not target_hwnd:
        return None

    # Hard safety gate for NVDA/wxWidgets surfaces such as NVDA Log Viewer.
    # These are Win32/IAccessible controls and were the surface on which a stale
    # lastFocusedUIAElement caused getNearestWindowHandle() to block MainThread.
    target_class = _window_class_name(target_hwnd)
    if target_class.startswith("wxwindow"):
        return None

    # This source exists specifically for browser/WebView focus races. Keep it
    # out of all other applications so stale UIA state from a previous window
    # can never stall an explicit MiniTray restore announcement.
    target_app = _window_process_name(target_hwnd)
    if target_app not in BROWSER_RESTORE_APPS:
        return None

    try:
        import UIAHandler
        import NVDAObjects.UIA as uiaObjects

        handler = getattr(UIAHandler, "handler", None)
        element = getattr(handler, "lastFocusedUIAElement", None) if handler else None
        if handler is None or element is None:
            return None
        window = int(handler.getNearestWindowHandle(element) or 0)
        if not window:
            return None
        obj = uiaObjects.UIA(windowHandle=window, UIAElement=element)
        obj = _descend_to_real_focus(obj)
        if (
            obj is not None
            and _focus_belongs_to_window(obj, target_hwnd)
            and _restore_object_is_meaningful(obj)
        ):
            return obj
    except Exception:
        # This is opportunistic. If a browser provider is stale/destroyed,
        # abandon this candidate and let the already-collected O(1) sources win.
        pass
    return None


def _build_focus_sequence_from_object(obj):
    """Build deterministic focus speech from one already-resolved object."""
    if obj is None:
        return False, [], "unavailable"
    if _generic_focus_is_container_only(obj):
        return False, [], "container"

    # Terminal-role objects are intentionally line-oriented: the prompt/current
    # line is more useful than the broad terminal object. Document-role objects
    # do not use this path because a document caret/review position can move
    # independently of Windows keyboard focus.
    if _is_terminal_object(obj):
        try:
            line_text, _text_obj, _position = _line_text_from_object(obj)
        except Exception:
            line_text = ""
        if line_text:
            # Immediately after a hide/restore handoff, some console providers
            # briefly expose the top-level window caption as POSITION_CARET.
            # Treat that as provider scaffolding, not as the terminal prompt.
            # Falling through to NVDA's normal object speech lets Terminal's
            # own focus presentation supply the real prompt/current buffer line.
            try:
                root_hwnd = int(_root_window_handle(obj) or 0)
                window_title = _window_text(root_hwnd) if root_hwnd else ""
            except Exception:
                window_title = ""
            normalized_line = " ".join(line_text.split()).casefold()
            normalized_title = " ".join(window_title.split()).casefold()
            # Console providers can briefly expose a caption-derived banner such
            # as "<window title> <version>" as POSITION_CARET. Treat any simple
            # prefix-equivalent caption line as title-like, not just an exact
            # match. This is application-independent and lets the bounded full-
            # buffer fallback recover the actual prompt/current line.
            title_like_line = bool(
                normalized_line
                and normalized_title
                and (
                    normalized_line == normalized_title
                    or normalized_line.startswith(normalized_title + " ")
                    or normalized_title.startswith(normalized_line + " ")
                )
            )
            if not title_like_line:
                return True, [line_text], "current line"

            # POSITION_CARET is the broken part in this provider state. Query
            # the terminal story only for this anomaly and take the last
            # non-empty line that is not the top-level caption. This mirrors
            # what a user expects from NVDA+Up Arrow at a console prompt without
            # making whole-buffer reads part of the normal restore path.
            try:
                info = obj.makeTextInfo(textInfos.POSITION_ALL)
                story = (getattr(info, "text", "") or "").replace("\r\n", "\n")
                for story_line in reversed(story.split("\n")):
                    candidate = story_line.rstrip("\r")
                    normalized_candidate = " ".join(candidate.split()).casefold()
                    candidate_title_like = bool(
                        normalized_candidate
                        and normalized_title
                        and (
                            normalized_candidate == normalized_title
                            or normalized_candidate.startswith(normalized_title + " ")
                            or normalized_title.startswith(normalized_candidate + " ")
                        )
                    )
                    if normalized_candidate and not candidate_title_like:
                        log.info(
                            "Recovered terminal prompt from buffer after title-like caret line: "
                            "hwnd=%s caret=%r prompt=%r",
                            root_hwnd,
                            line_text,
                            candidate,
                        )
                        return True, [candidate], "terminal buffer last line"
            except Exception:
                log.debugWarning(
                    "Could not recover terminal prompt from full buffer",
                    exc_info=True,
                )

            log.info(
                "Ignored terminal caret line equal to window title; using native object speech: "
                "hwnd=%s text=%r",
                root_hwnd,
                line_text,
            )

    try:
        sequence = _freeze_focus_speech_sequence(
            list(
                speech.getObjectSpeech(
                    obj,
                    reason=controlTypes.OutputReason.FOCUS,
                )
            )
        )
    except Exception:
        log.debugWarning(
            "Could not build focused-control speech sequence",
            exc_info=True,
        )
        sequence = []

    if not _focus_sequence_is_meaningful(sequence):
        return False, [], "unusable speech"

    sequence, line_normalized = _normalize_multiline_edit_to_caret_line(
        sequence,
        obj,
    )
    if line_normalized:
        return True, sequence, "caret line: %s" % _focus_object_summary(obj)
    return True, sequence, _focus_object_summary(obj)


def _restore_role_score(obj):
    """Score a control by how useful it is as the user's restored focus."""
    if obj is None:
        return -10000
    try:
        role = obj.role
    except Exception:
        role = None
    enum = getattr(controlTypes, "Role", None)
    if enum is None:
        return 0

    def roles(*names):
        return {getattr(enum, name, None) for name in names} - {None}

    try:
        unknown = getattr(enum, "UNKNOWN", None)
        name = (getattr(obj, "name", "") or "").strip()
        if unknown is not None and role == unknown and not name:
            return -9000
    except Exception:
        pass
    if role in roles("WINDOW", "APPLICATION", "FRAME", "PANE"):
        return -1200
    if role in roles("EDITABLETEXT", "EDIT", "TERMINAL"):
        return 1000
    if role in roles(
        "LISTITEM", "LIST_ITEM", "TREEVIEWITEM", "TREE_VIEW_ITEM",
        "MENUITEM", "MENU_ITEM", "BUTTON", "CHECKBOX", "CHECK_BOX",
        "RADIOBUTTON", "RADIO_BUTTON", "COMBOBOX", "COMBO_BOX",
        "LINK", "TAB", "SLIDER", "SPINBUTTON", "SPIN_BUTTON",
        "TABLECELL", "TABLE_CELL", "CELL",
    ):
        return 800
    if role in roles("DOCUMENT"):
        return 450
    if role in roles("LIST", "TREEVIEW", "TREE_VIEW", "TABLE", "TABCONTROL", "TAB_CONTROL"):
        return 250
    return 100


def _restore_candidate_score(obj, target_hwnd, source_weight=0):
    if obj is None or not _focus_belongs_to_window(obj, target_hwnd):
        return -10000
    score = source_weight + _restore_role_score(obj)
    try:
        states = getattr(obj, "states", set()) or set()
        state_enum = getattr(controlTypes, "State", None)
        focused = getattr(state_enum, "FOCUSED", None) if state_enum else None
        focusable = getattr(state_enum, "FOCUSABLE", None) if state_enum else None
        if focused is not None and focused in states:
            score += 3500
        if focusable is not None and focusable in states:
            score += 250
    except Exception:
        pass
    try:
        if (getattr(obj, "name", "") or "").strip():
            score += 80
    except Exception:
        pass
    try:
        if _safe_automation_id(obj):
            score += 50
    except Exception:
        pass
    return score


def _remember_usable_focus_object(obj, source="gainFocus"):
    """Remember the last real control for every top-level window.

    This is deliberately application-independent.  Broad window/application/
    frame/pane events never overwrite a previously useful child control.
    """
    if obj is None:
        return
    root = int(_root_window_handle(obj) or 0)
    if not root:
        return
    if source == "gainFocus" and _application_owns_focus_speech(root):
        # Passive application-owned caching must not consume getObjectSpeech(FOCUS) before
        # the real event or query extra provider properties on each menu move.
        # The application supplies its own restoration candidate through its appModule.
        _last_usable_focus_by_window.pop(root, None)
        return
    if _generic_focus_is_container_only(obj):
        return
    prepared, sequence, speech_source = _build_focus_sequence_from_object(obj)
    if not prepared or not sequence:
        return
    try:
        app_name = _window_process_name(root)
    except Exception:
        app_name = ""
    context_sequence = []
    try:
        context_sequence, _context_source = _build_focus_container_sequence(
            obj,
            root,
        )
    except Exception:
        context_sequence = []

    _last_usable_focus_by_window[root] = {
        "obj": obj,
        "sequence": list(sequence),
        "context_sequence": list(context_sequence or []),
        "signature": _restore_focus_signature(obj),
        "source": "%s: %s" % (source, speech_source),
        "app": app_name,
        "pid": int(_object_process_id(obj) or _window_process_id(root) or 0),
        "window_title": (_window_text(root) or "").strip(),
        "time": time.monotonic(),
    }
    while len(_last_usable_focus_by_window) > RESTORE_FOCUS_CACHE_LIMIT:
        oldest = min(
            _last_usable_focus_by_window,
            key=lambda hwnd: _last_usable_focus_by_window[hwnd].get("time", 0.0),
        )
        _last_usable_focus_by_window.pop(oldest, None)
    _schedule_focus_cache_persist()




def _resolve_restore_focus_object(target_hwnd):
    """Resolve focus using only bounded O(1) sources.

    Never enumerate an accessibility subtree here.  Provider child/next access
    can block NVDA's main thread for seconds, which is incompatible with a
    deterministic restore speech deadline.
    """
    candidates = []

    try:
        obj = _get_fresh_operating_system_focus()
    except Exception:
        obj = None
    if obj is not None:
        candidates.append((_descend_to_real_focus(obj), "operating-system focus", 2200))

    try:
        obj = _descend_to_real_focus(api.getFocusObject())
    except Exception:
        obj = None
    if obj is not None:
        candidates.append((obj, "NVDA current focus", 2000))

    # A focus event can be queued before api.getFocusObject() is updated.
    try:
        obj = _descend_to_real_focus(getattr(eventHandler, "lastQueuedFocusObject", None))
    except Exception:
        obj = None
    if obj is not None:
        candidates.append((obj, "NVDA last queued focus", 2350))

    # Ask the target window's accessibility root for its own activeChild/accFocus
    # chain. This remains O(depth) and works even when no new Windows focus event
    # was generated for the restored window.
    obj = _get_window_active_child_focus_object(target_hwnd)
    if obj is not None:
        candidates.append((obj, "window activeChild focus", 2550))

    # Classic controls often expose their exact focused HWND through the
    # target GUI thread even when NVDA still has a broad/temporary object.
    obj = _get_gui_thread_focus_object(target_hwnd)
    if obj is not None:
        candidates.append((obj, "GUI-thread focused control", 2450))

    # Chromium/WebView UIA focus can be known to NVDA's UIA handler before a
    # public gainFocus event reaches this global plugin.
    obj = _get_last_focused_uia_object(target_hwnd)
    if obj is not None:
        candidates.append((obj, "last raw UIA focus", 2500))

    cached = _last_usable_focus_by_window.get(int(target_hwnd or 0))
    if cached:
        current_app = _window_process_name(target_hwnd)
        current_pid = _window_process_id(target_hwnd)
        cached_pid = int(cached.get("pid", 0) or 0)
        if (
            (not cached.get("app") or cached.get("app") == current_app)
            and (not cached_pid or not current_pid or cached_pid == current_pid)
        ):
            candidates.append((cached.get("obj"), "last focused control", 1700))

    # MiniTray may have explicitly cached the focused object before hiding.
    # Search the small dictionary by target HWND rather than walking UIA/IA2.
    for (saved_hwnd, _saved_pid), saved_obj in list(_saved_focus_objects.items()):
        if int(saved_hwnd or 0) == int(target_hwnd or 0):
            candidates.append((saved_obj, "pre-hide focus cache", 1600))
            break

    best = None
    best_source = "unavailable"
    best_score = -10000
    for obj, source, weight in candidates:
        if (
            obj is None
            or not _focus_belongs_to_window(obj, target_hwnd)
            or not _restore_object_is_meaningful(obj)
        ):
            continue
        score = _restore_candidate_score(obj, target_hwnd, weight)
        if score > best_score:
            best = obj
            best_source = source
            best_score = score

    if best is not None:
        return best, best_source
    return None, "unavailable"



def _restore_sequence_is_title_only(state, sequence):
    """Reject a native sequence that is merely the restored window title."""
    strings = [
        item.strip()
        for item in _plain_strings(sequence or [])
        if isinstance(item, str) and item.strip()
    ]
    if not strings:
        return True
    spoken = (state.get("spoken_text", "") or "").strip()
    plain_title = spoken
    if plain_title.casefold().startswith("restored "):
        plain_title = plain_title[len("restored "):].strip()
    first = strings[0].casefold()
    return first in {spoken.casefold(), plain_title.casefold()}


def _native_sequence_matches_focus_object(obj, sequence):
    """Conservatively tie already-generated native speech to a focus object."""
    if obj is None or not _restore_object_is_meaningful(obj):
        return False
    strings = [
        item.strip()
        for item in _plain_strings(sequence or [])
        if isinstance(item, str) and item.strip()
    ]
    if not strings or not _focus_sequence_is_meaningful(strings):
        return False

    # Legacy/Windows Console focus speech commonly has the useful shape
    #     ["terminal", "PS D:\\Git\\atlas_ide>"]
    # while the focus object's accessible name is merely the host caption. The
    # ordinary name-containment test below therefore rejects the *real prompt*
    # even though NVDA generated it for this exact focused terminal.  A native
    # sequence that explicitly identifies the terminal role and also contains
    # a second non-role item is strong enough evidence for terminal objects.
    if _is_terminal_object(obj):
        terminal_items = [item.casefold() for item in strings]
        if "terminal" in terminal_items:
            payload = [
                item for item in strings
                if item.casefold() not in {"terminal", "window"}
            ]
            if payload:
                return True

    try:
        name = (getattr(obj, "name", "") or "").strip()
    except Exception:
        name = ""
    if name:
        folded_name = name.casefold()
        if not any(folded_name in item.casefold() for item in strings):
            return False
    return True


def _remember_generated_focus_sequence(obj, sequence, source="native speech"):
    """Remember focus speech NVDA already generated, avoiding a second COM call."""
    if obj is None:
        return
    root = int(_root_window_handle(obj) or 0)
    if not root or not _restore_object_is_meaningful(obj):
        return
    frozen = _freeze_focus_speech_sequence(list(sequence or []))
    if not frozen or not _focus_sequence_is_meaningful(frozen):
        return
    context_sequence = []
    try:
        context_sequence, _context_source = _build_focus_container_sequence(
            obj,
            root,
        )
    except Exception:
        context_sequence = []
    _last_usable_focus_by_window[root] = {
        "obj": obj,
        "sequence": list(frozen),
        "context_sequence": list(context_sequence or []),
        "signature": _restore_focus_signature(obj),
        "source": source,
        "app": _window_process_name(root),
        "pid": int(_object_process_id(obj) or _window_process_id(root) or 0),
        "window_title": (_window_text(root) or "").strip(),
        "time": time.monotonic(),
    }
    while len(_last_usable_focus_by_window) > RESTORE_FOCUS_CACHE_LIMIT:
        oldest = min(
            _last_usable_focus_by_window,
            key=lambda hwnd: _last_usable_focus_by_window[hwnd].get("time", 0.0),
        )
        _last_usable_focus_by_window.pop(oldest, None)
    _schedule_focus_cache_persist()


def _capture_restore_transaction_focus_from_sequence(state, obj, sequence, source):
    """Use native focus speech already produced by NVDA when rebuilding fails."""
    if state is None or obj is None:
        return False
    if state.get("appmodule_focus_normalizer_active"):
        return False
    target_hwnd = int(state.get("target_hwnd", 0) or 0)
    if (
        not target_hwnd
        or not _focus_belongs_to_window(obj, target_hwnd)
        or _restore_sequence_is_title_only(state, sequence)
        or not _native_sequence_matches_focus_object(obj, sequence)
    ):
        return False
    frozen = _freeze_focus_speech_sequence(list(sequence or []))
    if not frozen or not _focus_sequence_is_meaningful(frozen):
        return False
    # For terminals, native focus speech is more authoritative than rebuilding
    # object speech: it is the only path that carries the actual console prompt.
    source_weight = 2750 if _is_terminal_object(obj) else 2475
    score = _restore_candidate_score(obj, target_hwnd, source_weight)
    if score < int(state.get("captured_focus_score", -10000) or -10000):
        return False
    state["captured_focus_score"] = score
    state["captured_focus_object"] = obj
    state["captured_focus_sequence"] = list(frozen)
    state["captured_focus_signature"] = _restore_focus_signature(obj)
    state["captured_focus_source"] = source
    state["captured_focus_summary"] = _focus_object_summary(obj)
    _remember_generated_focus_sequence(obj, frozen, source=source)
    return True


def _capture_restore_transaction_focus_from_object(state, obj, source):
    """Freeze one useful focus object already delivered by NVDA.

    This is intentionally bounded: it never searches descendants.  gainFocus
    and native speech events tell us which object NVDA already considers
    focused, so we retain the best such object for the restore transaction.
    """
    if state is None or obj is None:
        return False
    if state.get("appmodule_focus_normalizer_active"):
        return False
    target_hwnd = int(state.get("target_hwnd", 0) or 0)
    if not target_hwnd or not _focus_belongs_to_window(obj, target_hwnd):
        return False
    obj = _descend_to_real_focus(obj)
    if obj is None or not _restore_object_is_meaningful(obj):
        return False
    prepared, sequence, speech_source = _build_focus_sequence_from_object(obj)
    if not prepared or not sequence or not _focus_sequence_is_meaningful(sequence):
        return False
    score = _restore_candidate_score(obj, target_hwnd, 2500)
    if score < int(state.get("captured_focus_score", -10000) or -10000):
        return False
    state["captured_focus_score"] = score
    state["captured_focus_object"] = obj
    state["captured_focus_sequence"] = list(sequence)
    state["captured_focus_signature"] = _restore_focus_signature(obj)
    state["captured_focus_source"] = "%s: %s" % (source, speech_source)
    state["captured_focus_summary"] = _focus_object_summary(obj)
    _remember_usable_focus_object(obj, source=source)
    return True


def _capture_restore_focus_snapshot(item, reason="capture"):
    """Freeze the best bounded focus speech without any descendant scan."""
    target_hwnd = int(item.get("target_hwnd", 0) or 0)
    state = _restore_transactions.get(int(item.get("restore_token", 0) or 0))

    # Highest confidence: a genuine gainFocus/native focus object already
    # observed during this exact restore transaction.
    if state and state.get("captured_focus_sequence"):
        item["settled_focus_object"] = state.get("captured_focus_object")
        item["settled_focus_sequence"] = list(state["captured_focus_sequence"])
        item["settled_focus_source"] = "%s transaction focus: %s" % (
            reason,
            state.get("captured_focus_source", "gainFocus"),
        )
        item["settled_focus_signature"] = state.get("captured_focus_signature")
        item["settled_context_included"] = bool(
            state.get("captured_context_included")
        )
        return True

    if state and state.get("appmodule_focus_normalizer_active"):
        return False

    obj, source = _resolve_restore_focus_object(target_hwnd)
    if obj is not None and _restore_object_is_meaningful(obj):
        prepared, sequence, speech_source = _build_focus_sequence_from_object(obj)
        if prepared and sequence and _focus_sequence_is_meaningful(sequence):
            item["settled_focus_object"] = obj
            item["settled_focus_sequence"] = list(sequence)
            item["settled_focus_source"] = "%s %s: %s" % (
                reason, source, speech_source
            )
            item["settled_focus_signature"] = _restore_focus_signature(obj)
            _remember_usable_focus_object(obj, source="restore")
            return True

    # A frozen sequence can outlive a provider object across hide/show.
    cached = _last_usable_focus_by_window.get(target_hwnd)
    current_pid = int(item.get("target_pid", 0) or _window_process_id(target_hwnd) or 0)
    cached_pid = int(cached.get("pid", 0) or 0) if cached else 0
    if (
        cached
        and cached.get("sequence")
        and (not cached_pid or not current_pid or cached_pid == current_pid)
        and _focus_sequence_is_meaningful(cached.get("sequence"))
    ):
        item["settled_focus_object"] = cached.get("obj")
        context_sequence = list(cached.get("context_sequence", []) or [])
        item["settled_focus_sequence"] = context_sequence + list(cached["sequence"])
        item["settled_context_included"] = bool(context_sequence)
        item["settled_focus_source"] = "%s cached sequence: %s" % (
            reason, cached.get("source", "last focus")
        )
        item["settled_focus_signature"] = cached.get("signature")
        return True
    return False


def _focus_hierarchy_context_roles():
    """Roles that form a useful first level above a focused leaf.

    This is deliberately application-independent.  We use NVDA role semantics
    rather than process names, window classes, or product-specific UI labels.
    """
    enum = getattr(controlTypes, "Role", None)
    if enum is None:
        return set()
    return {
        getattr(enum, name, None)
        for name in (
            "DOCUMENT", "LIST", "TREEVIEW", "TREE_VIEW",
            "TABLE", "GRID", "TABCONTROL", "TAB_CONTROL", "DIALOG",
        )
    } - {None}


def _focus_hierarchy_weak_roles():
    """Broad/transitional roles that should never beat a real focused leaf."""
    enum = getattr(controlTypes, "Role", None)
    if enum is None:
        return set()
    return {
        getattr(enum, name, None)
        for name in (
            "WINDOW", "APPLICATION", "FRAME", "PANE", "GROUPING",
            "LANDMARK", "SECTION",
        )
    } - {None}


def _focus_hierarchy_strip_window_prefix(sequence, target_hwnd):
    """Remove only a duplicate top-level title/``window`` prefix.

    Container speech is generated from a real ancestor object.  Some providers
    include the top-level window title in that object's focus presentation.  The
    title has already been spoken by the transaction, so keep the ancestor's
    own name/role but drop that duplicate prefix.
    """
    frozen = _freeze_focus_speech_sequence(sequence)
    if not frozen:
        return []
    try:
        title = _focus_hierarchy_norm(_window_text(int(target_hwnd or 0)))
    except Exception:
        title = ""
    result = []
    dropping_prefix = True
    for item in frozen:
        if not isinstance(item, str):
            if result:
                result.append(item)
            continue
        value = item.strip()
        if not value:
            continue
        norm = _focus_hierarchy_norm(value)
        if dropping_prefix and title and norm == title:
            continue
        if dropping_prefix and norm == "window":
            continue
        dropping_prefix = False
        result.append(item)
    if not result or not _focus_sequence_is_meaningful(result):
        return []
    return result


def _build_focus_container_sequence(focus_obj, target_hwnd):
    """Return the nearest meaningful structural ancestor using NVDA speech.

    The rule is generic for every application: walk only the focused object's
    bounded parent chain inside the same top-level HWND and select the nearest
    DOCUMENT/LIST/TREE/TABLE/GRID/TABCONTROL ancestor.  Whatever NVDA calls that
    real object is used verbatim; no app name or hard-coded UI label is required.
    """
    if focus_obj is None:
        return [], "no focused object"
    context_roles = _focus_hierarchy_context_roles()
    if not context_roles:
        return [], "role enum unavailable"

    current = focus_obj
    seen = set()
    for depth in range(1, 10):
        try:
            parent = getattr(current, "parent", None)
        except Exception:
            break
        if parent is None or id(parent) in seen:
            break
        seen.add(id(parent))
        try:
            root_hwnd = int(_root_window_handle(parent) or 0)
        except Exception:
            root_hwnd = 0
        if root_hwnd and root_hwnd != int(target_hwnd or 0):
            break
        try:
            role = parent.role
        except Exception:
            role = None
        if role in context_roles:
            try:
                sequence = list(
                    speech.getObjectSpeech(
                        parent,
                        reason=controlTypes.OutputReason.FOCUS,
                    )
                )
                sequence = _focus_hierarchy_strip_window_prefix(sequence, target_hwnd)
            except Exception:
                log.debugWarning(
                    "Unable to build generic focus-container speech from %s",
                    _focus_object_summary(parent),
                    exc_info=True,
                )
                return [], "container speech failed"
            if sequence and _focus_sequence_is_meaningful(sequence):
                return sequence, "ancestor depth %s: %s" % (
                    depth, _focus_object_summary(parent)
                )
        current = parent
    return [], "no structural ancestor"












# ------------------------------------------------ deterministic Alt+Tab

def _is_alt_tab_gesture(gesture):
    keys = _normalized_gesture_keys(gesture)
    return keys in {
        frozenset({"alt", "tab"}),
        frozenset({"alt", "shift", "tab"}),
    }


def _is_alt_f4_gesture(gesture):
    """Recognize Alt+F4 without taking ownership of the gesture."""
    return _normalized_gesture_keys(gesture) == frozenset({"alt", "f4"})


def _alt_f4_diag_active():
    return time.monotonic() < float(_alt_f4_diag_until or 0.0)


def _arm_alt_f4_diagnostic():
    """Passively trace the native close/reveal transition for a short window."""
    global _alt_f4_diag_serial, _alt_f4_diag_until
    _alt_f4_diag_serial += 1
    _alt_f4_diag_until = time.monotonic() + ALT_F4_DIAGNOSTIC_MS / 1000.0
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
        fg_class = winUser.getClassName(foreground) if foreground else ""
        fg_title = _window_text(foreground) if foreground else ""
    except Exception:
        foreground = 0
        fg_class = ""
        fg_title = ""
    log.info(
        "Alt+F4 diagnostic armed: serial=%s foreground=%s class=%r title=%r windowMs=%s",
        _alt_f4_diag_serial,
        foreground,
        fg_class,
        fg_title,
        ALT_F4_DIAGNOSTIC_MS,
    )


def _alt_f4_snapshot_visible_windows():
    """Return eligible pre-close top-level HWNDs in current Z order."""
    windows = []
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetTopWindow(0) or 0)
        visited = set()
        while hwnd and hwnd not in visited and len(visited) < 256:
            visited.add(hwnd)
            if _startup_focus_target_is_eligible(hwnd):
                windows.append(hwnd)
            hwnd = int(user32.GetWindow(hwnd, 2) or 0)  # GW_HWNDNEXT
    except Exception:
        log.debugWarning("Unable to snapshot Alt+F4 pre-close windows", exc_info=True)
    return windows


def _alt_f4_source_is_guarded_chromium(hwnd):
    hwnd = int(hwnd or 0)
    if not hwnd:
        return False
    return bool(
        _window_class_name(hwnd) in ALT_F4_ORPHAN_CLASSES
        and (_window_process_name(hwnd) or "").casefold() in ALT_F4_ORPHAN_APPS
    )


def _alt_f4_candidate_needs_validation(hwnd, state=None):
    """True for a same-browser Chromium foreground arising after guarded close."""
    state = state if state is not None else _alt_f4_orphan_state
    hwnd = int(hwnd or 0)
    if state is None or not hwnd or hwnd == int(state.get("source_hwnd", 0) or 0):
        return False
    if _window_class_name(hwnd) not in ALT_F4_ORPHAN_CLASSES:
        return False
    candidate_app = (_window_process_name(hwnd) or "").casefold()
    source_app = (state.get("source_app", "") or "").casefold()
    # During process teardown QueryFullProcessImageName can fail.  An empty app
    # name is therefore still structurally suspicious when the window class is
    # Chromium and the source was a guarded Chromium application.
    return not candidate_app or not source_app or candidate_app == source_app


def _alt_f4_foreground_has_usable_focus(hwnd):
    """Require a meaningful focused descendant that belongs to the foreground."""
    hwnd = int(hwnd or 0)
    if not hwnd:
        return False

    candidates = []
    try:
        candidates.append((api.getFocusObject(), "NVDA focus"))
    except Exception:
        pass
    try:
        resolved, source = _resolve_startup_focus_object(hwnd)
        candidates.append((resolved, source))
    except Exception:
        pass

    seen = set()
    for obj, _source in candidates:
        if obj is None or id(obj) in seen:
            continue
        seen.add(id(obj))
        try:
            # For this guard, unlike generic MiniTray recovery, require a positive
            # top-level root match. A provider-only/stale object with root 0 must
            # never certify a post-close Chromium foreground as healthy.
            root = int(_root_window_handle(obj) or 0)
            if not root or root != hwnd:
                continue
            if _generic_focus_is_container_only(obj):
                continue
            if not _restore_object_is_meaningful(obj):
                continue
            # Force a small provider-backed read. Dead Chromium descendants often
            # survive as Python wrappers but fail as soon as role/states are read.
            getattr(obj, "role", None)
            getattr(obj, "states", None)
            return True
        except Exception:
            continue
    return False


def _finish_alt_f4_orphan_guard(generation, reason):
    global _alt_f4_orphan_state
    state = _alt_f4_orphan_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation or 0):
        return
    log.info(
        "Alt+F4 orphan guard ended: generation=%s reason=%s source=%s candidate=%s",
        generation,
        reason,
        state.get("source_hwnd", 0),
        state.get("candidate_hwnd", 0),
    )
    _alt_f4_orphan_state = None


def _alt_f4_recovery_target(state, orphan_hwnd):
    """Choose the next still-live window from the pre-Alt+F4 visible snapshot."""
    source = int(state.get("source_hwnd", 0) or 0)
    orphan_hwnd = int(orphan_hwnd or 0)
    order = [int(hwnd or 0) for hwnd in (state.get("preexisting_order") or []) if hwnd]
    if not order:
        return 0

    # Prefer windows that were behind the closing source in its original Z order.
    try:
        source_index = order.index(source)
        ordered = order[source_index + 1:] + order[:source_index]
    except ValueError:
        ordered = order

    for hwnd in ordered:
        if hwnd in {source, orphan_hwnd}:
            continue
        if _startup_focus_target_is_eligible(hwnd):
            return hwnd
    return 0


def _alt_f4_verify_recovery(target_hwnd, attempt=0):
    """Synchronize NVDA after successful recovery, or safely fall back to Desktop."""
    target_hwnd = int(target_hwnd or 0)
    try:
        actual = int(winUser.getForegroundWindow() or 0)
    except Exception:
        actual = 0

    if target_hwnd and actual == target_hwnd:
        if _alt_f4_foreground_has_usable_focus(target_hwnd):
            try:
                _sync_nvda_to_startup_window(target_hwnd)
            except Exception:
                log.debugWarning("Unable to synchronize Alt+F4 recovery focus", exc_info=True)
            _remember_last_real_foreground(target_hwnd, "Alt+F4 orphan recovery")
            log.info(
                "Alt+F4 orphan recovery completed: hwnd=%s title=%r",
                target_hwnd,
                _window_text(target_hwnd),
            )
            return
        if attempt < ALT_F4_ORPHAN_RECOVERY_MAX_ATTEMPTS:
            core.callLater(
                ALT_F4_ORPHAN_RECOVERY_RETRY_MS,
                _alt_f4_verify_recovery,
                target_hwnd,
                attempt + 1,
            )
            return

    log.info(
        "Alt+F4 orphan recovery falling back to Desktop: requested=%s actual=%s attempt=%s",
        target_hwnd,
        actual,
        attempt,
    )
    _restore_startup_desktop_focus()


def _recover_alt_f4_orphan(generation, orphan_hwnd):
    state = _alt_f4_orphan_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation or 0):
        return
    orphan_hwnd = int(orphan_hwnd or 0)
    recovery_target = _alt_f4_recovery_target(state, orphan_hwnd)

    window_state = _window_focus_state
    if (
        window_state is not None
        and int(window_state.get("target_hwnd", 0) or 0) == orphan_hwnd
    ):
        _window_focus_finish(
            int(window_state.get("generation", 0) or 0),
            "Alt+F4 orphan foreground rejected",
        )

    log.warning(
        "Alt+F4 orphan Chromium foreground detected: generation=%s hwnd=%s app=%r "
        "class=%r title=%r recoveryTarget=%s",
        generation,
        orphan_hwnd,
        _window_process_name(orphan_hwnd),
        _window_class_name(orphan_hwnd),
        _window_text(orphan_hwnd),
        recovery_target,
    )
    _finish_alt_f4_orphan_guard(generation, "orphan Chromium foreground detected")

    if not recovery_target:
        _restore_startup_desktop_focus()
        return

    try:
        user32 = ctypes.windll.user32
        user32.BringWindowToTop(recovery_target)
        user32.SetForegroundWindow(recovery_target)
    except Exception:
        log.debugWarning("Unable to activate Alt+F4 recovery target", exc_info=True)
    core.callLater(
        ALT_F4_ORPHAN_RECOVERY_RETRY_MS,
        _alt_f4_verify_recovery,
        recovery_target,
        0,
    )


def _poll_alt_f4_orphan_guard(generation):
    state = _alt_f4_orphan_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation or 0):
        return

    now = time.monotonic()
    started_at = float(state.get("started_at", now) or now)
    if (now - started_at) * 1000.0 >= ALT_F4_ORPHAN_HARD_MS:
        _finish_alt_f4_orphan_guard(generation, "hard timeout without confirmed orphan")
        return

    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0

    source = int(state.get("source_hwnd", 0) or 0)
    if not foreground or foreground == source:
        core.callLater(ALT_F4_ORPHAN_RETRY_MS, _poll_alt_f4_orphan_guard, generation)
        return

    # A non-Chromium destination is the normal close/reveal path and needs no
    # intervention. Only same-browser Chrome_WidgetWin_1 windows are validated.
    if not _alt_f4_candidate_needs_validation(foreground, state):
        _finish_alt_f4_orphan_guard(generation, "normal non-Chromium foreground")
        return

    if _alt_f4_foreground_has_usable_focus(foreground):
        _remember_last_real_foreground(foreground, "Alt+F4 validated Chromium foreground")
        _finish_alt_f4_orphan_guard(generation, "Chromium foreground has usable focus")
        return

    previous_candidate = int(state.get("candidate_hwnd", 0) or 0)
    if previous_candidate != foreground:
        state["candidate_hwnd"] = foreground
        state["candidate_first_seen_at"] = now
        log.info(
            "Alt+F4 orphan guard validating Chromium foreground: generation=%s hwnd=%s "
            "app=%r class=%r title=%r",
            generation,
            foreground,
            _window_process_name(foreground),
            _window_class_name(foreground),
            _window_text(foreground),
        )

    first_seen = float(state.get("candidate_first_seen_at", now) or now)
    if (now - first_seen) * 1000.0 >= ALT_F4_ORPHAN_SETTLE_MS:
        _recover_alt_f4_orphan(generation, foreground)
        return

    core.callLater(ALT_F4_ORPHAN_RETRY_MS, _poll_alt_f4_orphan_guard, generation)


def _arm_alt_f4_orphan_guard():
    """Arm structural Chromium close validation before Windows handles Alt+F4."""
    global _alt_f4_orphan_generation, _alt_f4_orphan_state
    try:
        source = int(winUser.getForegroundWindow() or 0)
    except Exception:
        source = 0
    if not _alt_f4_source_is_guarded_chromium(source):
        _alt_f4_orphan_state = None
        return False

    _alt_f4_orphan_generation += 1
    generation = _alt_f4_orphan_generation
    _alt_f4_orphan_state = {
        "generation": generation,
        "source_hwnd": source,
        "source_pid": _window_process_id(source),
        "source_app": _window_process_name(source),
        "source_class": _window_class_name(source),
        "source_title": _window_text(source),
        "preexisting_order": _alt_f4_snapshot_visible_windows(),
        "candidate_hwnd": 0,
        "candidate_first_seen_at": 0.0,
        "started_at": time.monotonic(),
    }
    log.info(
        "Alt+F4 orphan guard armed: generation=%s source=%s pid=%s app=%r class=%r "
        "title=%r preexisting=%s",
        generation,
        source,
        _alt_f4_orphan_state.get("source_pid", 0),
        _alt_f4_orphan_state.get("source_app", ""),
        _alt_f4_orphan_state.get("source_class", ""),
        _alt_f4_orphan_state.get("source_title", ""),
        len(_alt_f4_orphan_state.get("preexisting_order") or []),
    )
    core.callLater(ALT_F4_ORPHAN_INITIAL_DELAY_MS, _poll_alt_f4_orphan_guard, generation)
    return True


def _raw_speech_diagnostic(sequence, args, kwargs):
    """Log speech exactly as it enters our global speech hook.

    This runs before every windows_ui_enhancements classifier/suppression branch.
    It is intentionally diagnostic-only and never changes the sequence.
    """
    alt_state = _alt_tab_state
    alt_active = alt_state is not None
    f4_active = _alt_f4_diag_active()
    if not alt_active and not f4_active:
        return
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
        fg_class = winUser.getClassName(foreground) if foreground else ""
        fg_title = _window_text(foreground) if foreground else ""
    except Exception:
        foreground = 0
        fg_class = ""
        fg_title = ""
    log.info(
        "RAW speech hook entry: altTabGen=%s altTabPhase=%s altReleased=%s "
        "altF4Serial=%s foreground=%s class=%r title=%r plain=%r raw=%r "
        "args=%r kwargs=%r",
        int(alt_state.get("generation", 0)) if alt_state else 0,
        alt_state.get("phase") if alt_state else "",
        bool(alt_state.get("alt_released")) if alt_state else False,
        _alt_f4_diag_serial if f4_active else 0,
        foreground,
        fg_class,
        fg_title,
        _plain_strings(sequence),
        sequence,
        args,
        kwargs,
    )


def _alt_key_is_down():
    try:
        # VK_MENU = 0x12. High bit means physically down.
        return bool(ctypes.windll.user32.GetAsyncKeyState(0x12) & 0x8000)
    except Exception:
        return False


def _control_key_is_down():
    """Return True while either physical Control key is down.

    Ctrl is NVDA's standard immediate speech-interrupt key.  The deterministic
    focus handoff code normally suppresses cancelSpeech calls so transient
    foreground/focus churn cannot clip a title.  A real Ctrl key press must
    override those guards, including during Alt+Tab, startup, ordinary window
    focus, and Log Viewer return announcements.
    """
    try:
        user32 = ctypes.windll.user32
        # VK_CONTROL / VK_LCONTROL / VK_RCONTROL.  Check all three because
        # keyboard layouts and low-level hooks differ in which virtual key they
        # expose while the cancellation request is processed on NVDA's thread.
        return any(
            bool(user32.GetAsyncKeyState(vk) & 0x8000)
            for vk in (0x11, 0xA2, 0xA3)
        )
    except Exception:
        return False


def _alt_tab_switcher_is_foreground():
    """Return True while Windows' native task switcher owns foreground.

    This check is deliberately Win32-only and does not touch the focused
    NVDAObject.  The task-switcher list item has special one-shot presentation
    state in NVDA (including row/column metadata).  Calling getObjectSpeech on
    that item before NVDA's real gainFocus handler can consume that presentation
    state, so ConceptSphereTools must leave the object completely untouched
    until the native focus pipeline has generated its speech.
    """
    try:
        hwnd = int(winUser.getForegroundWindow() or 0)
        if not hwnd:
            return False
        return _window_class_name(hwnd) in ALT_TAB_SWITCHER_CLASSES
    except Exception:
        return False


def _estimate_alt_tab_speech_ms(sequence):
    """Conservative duration used only for post-delivery duplicate guards."""
    text = " ".join(_plain_strings(sequence or []))
    if not text:
        return ALT_TAB_TITLE_MIN_MS
    words = len(text.split())
    punctuation = sum(text.count(ch) for ch in ".,;:!?-_")
    estimate = max(words * ALT_TAB_WORD_MS, len(text) * ALT_TAB_CHAR_MS)
    estimate += punctuation * ALT_TAB_PUNCT_MS + ALT_TAB_SEGMENT_TAIL_MS
    return max(ALT_TAB_TITLE_MIN_MS, min(estimate, ALT_TAB_SEGMENT_MAX_MS))


def _estimate_alt_tab_transition_ms(sequence):
    """Estimate the audible end of a title/position segment without a safety tail.

    This estimate drives *when the next audible phase may begin*. It is therefore
    intentionally tighter than the duplicate-speech guard above. No fixed pause
    is inserted between title and row/column.
    """
    text = " ".join(_plain_strings(sequence or []))
    if not text:
        return ALT_TAB_TRANSITION_MIN_MS
    words = len(text.split())
    punctuation = sum(text.count(ch) for ch in ".,;:!?-_")
    estimate = max(
        words * ALT_TAB_TRANSITION_WORD_MS,
        len(text) * ALT_TAB_TRANSITION_CHAR_MS,
    )
    estimate += punctuation * ALT_TAB_TRANSITION_PUNCT_MS
    return max(
        ALT_TAB_TRANSITION_MIN_MS,
        min(estimate, ALT_TAB_SEGMENT_MAX_MS),
    )


def _alt_tab_text_norm(text):
    return " ".join((text or "").casefold().split())


def _alt_tab_strip_known_prefix(sequence, title_text=""):
    """Freeze native Alt+Tab speech and remove only known duplicate prefix data.

    This deliberately does *not* parse English words such as ``row`` or
    ``column``.  NVDA may express task-switcher position differently depending
    on Windows/NVDA versions and localization.  While Alt is held, everything
    after the selected window title belongs to the task-switcher positional
    announcement unless it is the known native ``window`` token.
    """
    frozen = _freeze_focus_speech_sequence(sequence)
    if not frozen:
        return []

    title_norm = _alt_tab_text_norm(title_text)
    result = []
    dropping_prefix = True
    for item in frozen:
        if not isinstance(item, str):
            if not dropping_prefix:
                result.append(item)
            continue
        text = item.strip()
        if not text:
            continue
        norm = _alt_tab_text_norm(text)
        if dropping_prefix and title_norm and norm == title_norm:
            continue
        if norm == "window":
            continue
        dropping_prefix = False
        result.append(item)
    return result


def _alt_tab_extract_held_position_sequence(sequence, state):
    """Preserve native task-switcher positional speech losslessly while Alt is held."""
    return _alt_tab_strip_known_prefix(sequence, state.get("title_text", ""))


_ALT_TAB_GENERIC_TITLE_WORDS = frozenset({
    "application", "button", "check box", "checkbox", "combo box",
    "dialog", "document", "edit", "editable text", "frame", "group",
    "grouping", "landmark", "link", "list", "list item", "menu",
    "menu item", "pane", "radio button", "region", "section", "tab",
    "table", "terminal", "tree", "tree item", "unknown", "window",
    # Explorer's native focus container can be the first speech emitted after
    # a very fast Alt release. It is focus content, never a task-switcher
    # selected-window title.
    "items view",
})


def _alt_tab_title_text_is_plausible(text):
    """Reject role-only/task-switcher chatter as a selected-window title."""
    norm = _alt_tab_text_norm(text)
    if not norm or norm in _ALT_TAB_GENERIC_TITLE_WORDS:
        return False
    if re.fullmatch(r"(?:row|column)\s+\d+", norm):
        return False
    if norm in {"task switching", "foregroundstaging"}:
        return False
    return True


def _alt_tab_initial_title_corroboration_source(text, state):
    """Return the native source that proves ``text`` is the selected title.

    The speech hook is armed before Windows necessarily exposes the task
    switcher.  A live region or direct application announcement can therefore
    arrive in the same few-millisecond interval and must never be promoted to
    the Alt+Tab title merely because its text looks plausible.  Accept an
    initial title only when it agrees with one of three native facts:

    * the focused task-switcher list item's cached caption;
    * the caption of the real foreground window after it differs from the
      window being left; or
    * while the task switcher owns foreground and no focus hint has arrived
      yet, the exact caption of an existing visible top-level window.

    When a task-switcher focus hint exists it is authoritative.  A mismatching
    utterance is background/content speech even if it happens to equal some
    other window caption.
    """
    candidate = _alt_tab_text_norm(text)
    if not candidate or state is None:
        return ""

    hint_text = (state.get("switcher_title_hint") or "").strip()
    hint = _alt_tab_text_norm(hint_text)
    if hint:
        if candidate == hint:
            return "task-switcher focus hint"
        return ""

    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0
    source_hwnd = int(state.get("source_hwnd", 0) or 0)

    if foreground and not _alt_tab_is_switcher_hwnd(foreground):
        foreground_title = _alt_tab_text_norm(_window_text(foreground))
        if foreground != source_hwnd and candidate == foreground_title:
            return "real foreground caption"
        return ""

    if foreground and _alt_tab_is_switcher_hwnd(foreground):
        if _alt_tab_windows_with_exact_title(text):
            return "task-switcher speech plus visible window caption"

    return ""


def _alt_tab_split_initial_sequence(sequence):
    """Split the first native task-switcher utterance structurally.

    The first meaningful string is the selected window title.  Every frozen
    speech item after that title is preserved verbatim as native task-switcher
    positional metadata, except the standalone native ``window`` token.  This
    avoids depending on English ``row``/``column`` wording or any particular
    Windows/NVDA localization.
    """
    frozen = _freeze_focus_speech_sequence(sequence)
    if not frozen:
        return [], [], ""

    title_text = ""
    title_index = None
    for index, item in enumerate(frozen):
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text or text.casefold() == "window":
            continue
        title_text = text
        title_index = index
        break

    if not title_text or title_index is None:
        return [], [], ""
    if not _alt_tab_title_text_is_plausible(title_text):
        return [], [], ""

    position = []
    for item in frozen[title_index + 1:]:
        if isinstance(item, str):
            text = item.strip()
            if not text or text.casefold() == "window":
                continue
        position.append(item)

    return [title_text], position, title_text


def _alt_tab_sequence_is_duplicate_title_window(sequence, state):
    strings = _plain_strings(sequence)
    if not strings:
        return False
    title = _alt_tab_text_norm(state.get("title_text", ""))
    norms = [_alt_tab_text_norm(item) for item in strings]
    if "window" not in norms:
        return False
    if not title:
        return True
    return any(item == title for item in norms[:2])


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


def _alt_tab_extract_focus_sequence(sequence, state):
    """Strip native release-time title/window chatter and keep real focus."""
    frozen = _freeze_focus_speech_sequence(sequence)
    if not frozen:
        return []

    title = _alt_tab_text_norm(state.get("title_text", ""))
    strings = _plain_strings(frozen)
    norms = [_alt_tab_text_norm(item) for item in strings]

    # Pure title/window replay is native phase 2 and is never part of focus.
    if norms and all(item in {title, "window"} for item in norms if item):
        return []

    result = []
    dropping_prefix = True
    for item in frozen:
        if not isinstance(item, str):
            if result:
                result.append(item)
            continue
        text = item.strip()
        if not text:
            continue
        norm = _alt_tab_text_norm(text)
        if dropping_prefix and title and norm == title:
            continue
        if dropping_prefix and norm == "window":
            continue
        dropping_prefix = False
        result.append(item)

    if not result or not _focus_sequence_is_meaningful(result):
        return []
    result_strings = [_alt_tab_text_norm(item) for item in _plain_strings(result)]
    if result_strings and all(item in {title, "window"} for item in result_strings):
        return []
    return result


def _alt_tab_focus_matches_foreground():
    """Cheaply verify that NVDA's cached focus belongs to current foreground."""
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
        focus = api.getFocusObject()
        root = int(_root_window_handle(focus) or 0)
        return bool(foreground and root and foreground == root), foreground, root
    except Exception:
        return False, 0, 0


def _alt_tab_bind_target_identity(state, foreground, source):
    """Bind a released Alt+Tab selection to the real foreground HWND/PID.

    Task Switching can retain an old caption after an application changes its
    title in place. Once Alt is released and Windows exposes a non-switcher
    foreground different from the window being left, that HWND is stronger
    target evidence than the cached task-switcher caption.
    """
    if state is None or not state.get("alt_released"):
        return False
    try:
        foreground = int(foreground or 0)
    except Exception:
        foreground = 0
    if not foreground or _alt_tab_is_switcher_hwnd(foreground):
        return False

    bound_target = int(state.get("target_hwnd", 0) or 0)
    if bound_target:
        return _alt_tab_target_identity_matches(state, foreground)

    source_hwnd = int(state.get("source_hwnd", 0) or 0)
    if source_hwnd and foreground == source_hwnd:
        return False

    target_pid = int(_window_process_id(foreground) or 0)
    state["target_hwnd"] = foreground
    state["target_pid"] = target_pid
    state["target_identity_source"] = str(source or "foreground")
    state["resolved_foreground_title"] = (_window_text(foreground) or "").strip()
    log.info(
        "Bound Alt+Tab target by foreground identity: generation=%s source=%s "
        "sourceHwnd=%s target=%s pid=%s selectedTitle=%r foregroundTitle=%r",
        int(state.get("generation", 0) or 0),
        source,
        source_hwnd,
        foreground,
        target_pid,
        state.get("title_text", ""),
        state.get("resolved_foreground_title", ""),
    )
    return True


def _alt_tab_target_identity_matches(state, foreground):
    """Return True when foreground is the HWND/PID bound after Alt release."""
    if state is None:
        return False
    try:
        foreground = int(foreground or 0)
        target = int(state.get("target_hwnd", 0) or 0)
    except Exception:
        return False
    if not foreground or not target or foreground != target:
        return False

    expected_pid = int(state.get("target_pid", 0) or 0)
    current_pid = int(_window_process_id(foreground) or 0)
    if expected_pid and current_pid and expected_pid != current_pid:
        return False
    if not expected_pid and current_pid:
        state["target_pid"] = current_pid
    return True










WINDOW_FOCUS_POLICY_API = 1


def _focus_policy_call(name, *args, default=None):
    """First applicable loaded policy wins; None means use the generic fallback.

    Discover live instances on demand so either add-on load order and reloads
    work without imports between add-ons or stale registered bound methods.
    A policy may return [] to wait for verified focus; that is not a fallback.
    """
    import sys
    coordinator = sys.modules[__name__]
    for plugin in tuple(getattr(globalPluginHandler, "runningPlugins", ())):
        policy = getattr(plugin, "windowFocusPolicy", None)
        if (getattr(policy, "applicationLocal", False)
                or getattr(policy, "apiVersion", None) != WINDOW_FOCUS_POLICY_API
                or not getattr(policy, "active", False)):
            continue
        try:
            result = policy.call(name, coordinator, *args)
            if result is not None:
                if args and isinstance(args[0], dict):
                    args[0]["focus_policy_owner"] = policy
                return result
        except Exception:
            log.debugWarning("Window focus application policy failed: hook=%s", name, exc_info=True)
    return default


def _policy_dialog_owner_title(hwnd):
    return _focus_policy_call("dialog_owner_title", hwnd, default="")


def _policy_dialog_speech(sequence, args, kwargs):
    return _focus_policy_call("dialog_speech", sequence, args, kwargs, default=(False, None))


def _policy_dialog_target(state):
    return _focus_policy_call("dialog_target", state, default=(0, ""))


def _policy_focus_sequence(state):
    return _focus_policy_call("focus_sequence", state)


def _policy_queue_focus_immediately(state):
    return _focus_policy_call("queue_focus_immediately", state, default=False)


def _policy_task_title(text):
    return _focus_policy_call("task_title", text, default=False)


def releaseWindowFocusPolicy(policy):
    """Invalidate that policy's pending work when its add-on unloads."""
    for state, finish in ((_window_focus_state, _window_focus_finish),
                          (_alt_tab_state, _finish_alt_tab_transaction)):
        if state is not None and state.get("focus_policy_owner") is policy:
            finish(int(state.get("generation", 0) or 0), "application policy unloaded")


def _alt_tab_reconcile_bound_target_title(state, generation, source):
    """Replace a stale task-switcher title with the bound HWND's live caption."""
    if state is None:
        return False
    target = int(state.get("target_hwnd", 0) or 0)
    if not target or not _alt_tab_target_identity_matches(state, target):
        return False

    owner_title = _policy_dialog_owner_title(target)
    live_title = (owner_title or _window_text(target) or "").strip()
    old_title = (state.get("title_text") or "").strip()
    if owner_title and _policy_task_title(old_title):
        # The task caption and its active dialog are both correct. Replacing
        # the parent caption here cancels it and duplicates native dialog speech.
        state["resolved_foreground_title"] = _window_text(target)
        return False
    if (
        not _alt_tab_title_text_is_plausible(live_title)
        or not old_title
        or _alt_tab_text_norm(live_title) == _alt_tab_text_norm(old_title)
    ):
        return False

    state["task_switcher_title_text"] = old_title
    state["title_text"] = live_title
    state["title_sequence"] = [live_title]
    state["resolved_foreground_title"] = live_title
    state["title_reconciled_to_target"] = True
    duration_ms = _estimate_alt_tab_transition_ms([live_title])
    state["segment_end_at"] = time.monotonic() + duration_ms / 1000.0

    # Stop the stale caption before replacing it. Use the original cancellation
    # function so this deliberate correction cannot be blocked by our own
    # Alt+Tab cancellation guard.
    try:
        if _orig_cancel_speech is not None:
            _orig_cancel_speech()
    except Exception:
        log.debugWarning("Unable to cancel stale Alt+Tab title", exc_info=True)
    _orig_speak([live_title])
    log.info(
        "Replaced stale Alt+Tab task-switcher title from bound foreground: "
        "generation=%s source=%s target=%s pid=%s staleTitle=%r liveTitle=%r",
        generation,
        source,
        target,
        int(state.get("target_pid", 0) or 0),
        old_title,
        live_title,
    )
    return True


def _alt_tab_live_foreground_title_override(state, selected_title):
    """Return a live selected-window caption when Task Switching is stale."""
    if state is None or state.get("alt_released"):
        return ""
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
        source_hwnd = int(state.get("source_hwnd", 0) or 0)
    except Exception:
        return ""
    if (
        not foreground
        or not source_hwnd
        or foreground == source_hwnd
        or _alt_tab_is_switcher_hwnd(foreground)
    ):
        return ""

    owner_title = _policy_dialog_owner_title(foreground)
    if owner_title and _policy_task_title(selected_title):
        return ""
    live_title = (owner_title or _window_text(foreground) or "").strip()
    if (
        not _alt_tab_title_text_is_plausible(live_title)
        or _alt_tab_text_norm(live_title)
        == _alt_tab_text_norm(selected_title or "")
    ):
        return ""

    state["task_switcher_title_text"] = (selected_title or "").strip()
    state["pre_release_live_target_hwnd"] = foreground
    state["pre_release_live_target_pid"] = int(
        _window_process_id(foreground) or 0
    )
    log.info(
        "Replaced stale pre-release task-switcher title from live foreground: "
        "generation=%s sourceHwnd=%s target=%s pid=%s staleTitle=%r liveTitle=%r",
        int(state.get("generation", 0) or 0),
        source_hwnd,
        foreground,
        int(state.get("pre_release_live_target_pid", 0) or 0),
        selected_title,
        live_title,
    )
    return live_title



def _focus_hierarchy_norm(text):
    return " ".join((text or "").split()).strip().casefold()


def _focus_hierarchy_sequence_kind(sequence, target_hwnd=0, obj=None):
    """Classify focus speech by structure, never by application identity.

    When an NVDAObject is available, its role is authoritative.  Native speech
    fragments do not always carry their source object, so a small role-word
    fallback is retained only to distinguish structural context from transient
    ancestry.  No process name, browser family, Explorer class, or product name
    participates in this decision.
    """
    strings = _plain_strings(sequence or [])
    norms = [_focus_hierarchy_norm(item) for item in strings if item]
    if not norms:
        return "empty"

    if obj is not None:
        try:
            role = obj.role
        except Exception:
            role = None
        if role in _focus_hierarchy_context_roles():
            return "context"
        if role in _focus_hierarchy_weak_roles():
            return "weak"
        if role is not None:
            return "leaf"

    # Fallback for already-generated native speech where the originating object
    # is not passed through speech.speak.  These are NVDA role/presentation words,
    # not application-specific labels.
    context_role_words = {
        "document", "list", "tree", "tree view", "table", "grid",
        "tab control", "terminal", "dialog",
    }
    leaf_role_words = {
        "button", "edit", "editable text", "list item", "tree item",
        "menu item", "check box", "checkbox", "radio button", "combo box",
        "link", "tab", "slider", "spin button", "cell", "table cell",
    }
    weak_tokens = {
        "window", "application", "frame", "pane",
        "main landmark", "form landmark", "navigation landmark",
        "banner landmark", "contentinfo landmark", "complementary landmark",
        "landmark", "grouping", "group", "section",
    }
    if any(item in leaf_role_words for item in norms):
        return "leaf"
    if any(item in context_role_words for item in norms):
        return "context"
    if all(item in weak_tokens for item in norms):
        return "weak"
    return "leaf"


def _focus_hierarchy_leaf_score(sequence, obj=None):
    """Prefer a real focused control and richer native wording over placeholders."""
    score = 500
    strings = _plain_strings(sequence or [])
    score += min(120, len(strings) * 12)
    score += min(80, sum(len(item) for item in strings) // 4)
    if obj is not None:
        try:
            score += max(-400, min(1200, int(_restore_role_score(obj))))
        except Exception:
            pass
        try:
            states = getattr(obj, "states", set()) or set()
            state_enum = getattr(controlTypes, "State", None)
            focused = getattr(state_enum, "FOCUSED", None) if state_enum else None
            if focused is not None and focused in states:
                score += 300
        except Exception:
            pass
    return score


def _focus_hierarchy_sequence_identity(sequence):
    """Stable semantic identity for a captured focus fragment.

    The hierarchy collector polls NVDA's current focus while waiting for a
    candidate to settle. Re-observing the *same* speech must not reset the
    stability timer, otherwise a perfectly stable leaf can never become ready.
    """
    return tuple(
        _focus_hierarchy_norm(item)
        for item in _plain_strings(sequence or [])
        if _focus_hierarchy_norm(item)
    )


def _focus_hierarchy_current_leaf_object(target_hwnd):
    """Return a real focused leaf for target_hwnd from bounded NVDA sources.

    This is deliberately application-independent.  It prevents arbitrary
    document/browse-mode speech from being mistaken for keyboard focus while
    still allowing native leaf speech in lists, trees, dialogs, terminals, etc.
    """
    target_hwnd = int(target_hwnd or 0)
    if not target_hwnd:
        return None
    # api.getFocusObject() is authoritative when it already belongs to the
    # target window. If it says the document/container itself is focused, do
    # not resurrect an older queued child merely because it shares the HWND.
    try:
        current = api.getFocusObject()
    except Exception:
        current = None
    if current is not None:
        try:
            if int(_root_window_handle(current) or 0) == target_hwnd:
                return current if _focus_hierarchy_object_is_leaf(current) else None
        except Exception:
            pass

    # During a very narrow event handoff api.getFocusObject() can still point
    # at the previous window. In that case only, use NVDA's queued focus object.
    try:
        queued = getattr(eventHandler, "lastQueuedFocusObject", None)
    except Exception:
        queued = None
    if queued is not None:
        try:
            if (
                int(_root_window_handle(queued) or 0) == target_hwnd
                and _focus_hierarchy_object_is_leaf(queued)
            ):
                return queued
        except Exception:
            pass
    return None


def _focus_hierarchy_inline_context_leaf(sequence):
    """Split role+payload speech such as ``terminal, prompt`` generically.

    Most structural contexts arrive as a separate object/event.  Terminal-style
    providers often emit the role and current line in one speech call.  Treat
    the accessibility role as context and the remaining payload as the leaf so
    all applications still use the same context -> leaf composition model.
    """
    strings = [item.strip() for item in _plain_strings(sequence or []) if item and item.strip()]
    if len(strings) < 2:
        return [], []
    norms = [_focus_hierarchy_norm(item) for item in strings]
    inline_context_words = {"terminal"}
    for index, norm in enumerate(norms[:-1]):
        if norm not in inline_context_words:
            continue
        leaf = [
            item for item in strings[index + 1:]
            if _focus_hierarchy_norm(item) not in {"window", norm}
        ]
        if leaf:
            return [strings[index]], leaf
    return [], []


def _focus_hierarchy_leaf_is_placeholder(sequence):
    norms = {
        _focus_hierarchy_norm(item)
        for item in _plain_strings(sequence or [])
        if _focus_hierarchy_norm(item)
    }
    return bool(norms) and norms <= {"blank", "empty", "unavailable"}


def _focus_hierarchy_leaf_semantic_overlap(first, second):
    """True when two leaf presentations clearly refer to the same control."""
    first_items = {
        _focus_hierarchy_norm(item)
        for item in _plain_strings(first or [])
        if _focus_hierarchy_norm(item)
    }
    second_items = {
        _focus_hierarchy_norm(item)
        for item in _plain_strings(second or [])
        if _focus_hierarchy_norm(item)
    }
    generic = {
        "button", "edit", "editable text", "list item", "tree item",
        "menu item", "check box", "checkbox", "radio button", "combo box",
        "link", "tab", "slider", "spin button", "cell", "table cell",
        "terminal", "selected", "not selected", "focused", "blank",
        "collapsed", "expanded", "has details", "sub menu", "submenu",
    }
    first_specific = first_items - generic
    second_specific = second_items - generic
    if first_specific and second_specific and first_specific & second_specific:
        return True
    # Handle a provider that merges name/state into one string on one pass.
    for a in first_specific:
        for b in second_specific:
            if a and b and (a in b or b in a):
                return True
    return False


def _focus_hierarchy_punctuate_context(context):
    """Add a natural sentence pause before the focused leaf."""
    result = list(context or [])
    for index in range(len(result) - 1, -1, -1):
        item = result[index]
        if not isinstance(item, str):
            continue
        text = item.rstrip()
        if not text:
            continue
        if text[-1:] not in ".!?;:":
            result[index] = text + "."
        break
    return result


def _focus_hierarchy_consider(state, sequence, source="native", obj=None):
    """Merge one focus fragment into a transaction without committing it yet.

    The *_at timestamps mean "last semantic change", not "last observation".
    This distinction is critical because delivery polls the same focused object
    every FOCUS_HIERARCHY_RETRY_MS. Re-reading an unchanged leaf therefore
    leaves its stability clock alone and allows it to become deliverable.
    """
    if state is None:
        return False
    frozen = _freeze_focus_speech_sequence(sequence)
    if not frozen or not _focus_sequence_is_meaningful(frozen):
        return False
    target = int(state.get("target_hwnd", 0) or 0)

    # Some providers emit a structural role and its content in one call, most
    # notably TERMINAL + current line. Split that into the same two-level model
    # used everywhere else before classifying the fragment.
    inline_context, inline_leaf = _focus_hierarchy_inline_context_leaf(frozen)
    if inline_context and inline_leaf:
        real_leaf_obj = obj or _focus_hierarchy_current_leaf_object(target)
        if source.startswith("native") and (
            real_leaf_obj is None
            or not _native_sequence_matches_focus_object(real_leaf_obj, frozen)
        ):
            log.info(
                "Rejected native inline hierarchy not tied to real focus: "
                "target=%s source=%s speech=%r",
                target, source, _plain_strings(frozen),
            )
            return False
        _focus_hierarchy_consider(
            state,
            inline_context,
            source=source + " inline context",
            obj=None,
        )
        _focus_hierarchy_consider(
            state,
            inline_leaf,
            source=source + " inline leaf",
            obj=real_leaf_obj,
        )
        return True

    kind = _focus_hierarchy_sequence_kind(frozen, target, obj=obj)
    now = time.monotonic()

    if kind == "context":
        # Every context candidate is normalized against the current top-level
        # title, regardless of whether it came from native speech or a later
        # object sample. This prevents DOCUMENT speech such as
        # "<title>, document" from repeating the title already spoken.
        stripped = _focus_hierarchy_strip_window_prefix(frozen, target)
        if stripped:
            frozen = stripped
        else:
            return False
        current = state.get("focus_context_sequence") or []
        current_key = _focus_hierarchy_sequence_identity(current)
        new_key = _focus_hierarchy_sequence_identity(frozen)
        # Prefer the richer context if two equivalent container announcements
        # race (e.g. "Items View" then "Items View, list"). Crucially, an
        # identical poll is not a change and must not restart the wait timer.
        should_replace = False
        if not current:
            should_replace = True
        elif new_key != current_key and len(_plain_strings(frozen)) >= len(_plain_strings(current)):
            should_replace = True
        if should_replace:
            state["focus_context_sequence"] = list(frozen)
            state["focus_context_at"] = now
            state["focus_last_source"] = source
        return True

    if kind == "weak":
        # Keep weak ancestry only as an emergency fallback; never let it replace
        # a document/collection context or a real child control.
        if not state.get("focus_weak_sequence"):
            state["focus_weak_sequence"] = list(frozen)
            state["focus_weak_at"] = now
        return True

    if kind == "leaf":
        # A raw speech fragment is not proof of keyboard focus. Browse buffers
        # and Say All can emit links/headings while the real NVDA focus remains
        # the document. Require a bounded real leaf object before accepting an
        # object-less native leaf; event_gainFocus/object sampling remains the
        # authoritative path when providers are asynchronous.
        if obj is None and source.startswith("native"):
            obj = _focus_hierarchy_current_leaf_object(target)
            if obj is None or not _native_sequence_matches_focus_object(obj, frozen):
                log.info(
                    "Rejected native hierarchical leaf not tied to real focus: "
                    "target=%s source=%s focus=%s speech=%r",
                    target, source, _focus_object_summary(obj), _plain_strings(frozen),
                )
                return False

        score = _focus_hierarchy_leaf_score(frozen, obj=obj)
        current = state.get("focus_leaf_sequence") or []
        current_score = int(state.get("focus_leaf_score", -100000))
        current_key = _focus_hierarchy_sequence_identity(current)
        new_key = _focus_hierarchy_sequence_identity(frozen)
        current_source = state.get("focus_leaf_source", "") or ""

        # Replace when the semantic leaf actually changes or when the same leaf
        # becomes richer/more trustworthy. A later object resample may enrich a
        # native item (e.g. add "not selected"), but it must not replace an
        # authoritative native leaf with unrelated text from the same provider.
        should_replace = False
        if not current:
            should_replace = True
        elif new_key == current_key:
            should_replace = score > current_score
        else:
            related = (
                _focus_hierarchy_leaf_is_placeholder(current)
                or _focus_hierarchy_leaf_semantic_overlap(current, frozen)
                or not current_source.startswith("native")
                or source.startswith("native")
            )
            if related and score >= current_score:
                should_replace = True

        if should_replace:
            state["focus_leaf_sequence"] = list(frozen)
            state["focus_leaf_object_key"] = _native_focus_object_key(obj, target)
            state["focus_leaf_score"] = score
            state["focus_leaf_at"] = now
            state["focus_leaf_source"] = source
            state["focus_last_source"] = source
        return True
    return False


def _focus_hierarchy_object_is_leaf(obj):
    """True when obj is a specific control/item rather than a broad container."""
    if obj is None:
        return False
    try:
        role = obj.role
    except Exception:
        return False
    enum = getattr(controlTypes, "Role", None)
    if enum is None:
        return not _generic_focus_is_container_only(obj)
    broad = _focus_hierarchy_context_roles() | _focus_hierarchy_weak_roles()
    return role not in broad


def _focus_hierarchy_capture_current_object(state, source="current NVDA focus", expected_generation=None):
    """Sample the current focused object and enrich the transaction's leaf.

    This runs only after NVDA's real focus event has been allowed through. It
    therefore cannot consume task-switcher first-presentation metadata.
    """
    if state is None:
        return False
    if expected_generation is not None and int(state.get("generation", 0)) != int(expected_generation):
        return False
    target = int(state.get("target_hwnd", 0) or 0)
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
        if not target or foreground != target:
            return False
        obj = api.getFocusObject()
        if obj is None or int(_root_window_handle(obj) or 0) != target:
            return False
    except Exception:
        return False

    # If the real focus is still the collection/document, do not mistake it for
    # the final child. Native speech can still contribute the context level.
    if not _focus_hierarchy_object_is_leaf(obj):
        try:
            prepared, sequence, obj_source = _build_focus_sequence_from_object(obj)
        except Exception:
            prepared, sequence, obj_source = False, [], "container"
        if prepared and sequence:
            _focus_hierarchy_consider(
                state,
                sequence,
                source="%s (%s)" % (source, obj_source),
                obj=obj,
            )
        return False

    try:
        prepared, leaf_sequence, obj_source = _build_focus_sequence_from_object(obj)
    except Exception:
        return False
    if not prepared or not leaf_sequence:
        return False

    # Recover one structural context level for any application from the focused
    # object's bounded parent chain.  This gives list->item, document->control,
    # tree->item, table/grid->cell, etc. without knowing the process name.
    try:
        if not state.get("focus_context_sequence"):
            context, context_source = _build_focus_container_sequence(obj, target)
            if context:
                _focus_hierarchy_consider(
                    state,
                    context,
                    source="structural context: %s" % context_source,
                )
    except Exception:
        pass

    _focus_hierarchy_consider(
        state,
        leaf_sequence,
        source="%s (%s)" % (source, obj_source),
        obj=obj,
    )
    return True



def _focus_hierarchy_cached_descendant(target_hwnd):
    """Return a still-valid last focused leaf for target_hwnd, or None.

    The cache is keyed by the exact top-level HWND.  PID/app/title checks keep a
    live provider object from being reused after HWND recycling or navigation to
    a different top-level document. Persistent text-only records have obj=None
    and therefore can never move focus.
    """
    target_hwnd = int(target_hwnd or 0)
    if not target_hwnd:
        return None
    rec = _last_usable_focus_by_window.get(target_hwnd)
    if not rec:
        return None
    obj = rec.get("obj")
    if obj is None:
        return None
    try:
        current_pid = int(_window_process_id(target_hwnd) or 0)
        cached_pid = int(rec.get("pid", 0) or 0)
        if cached_pid and current_pid and cached_pid != current_pid:
            return None
        current_app = (_window_process_name(target_hwnd) or "").casefold()
        cached_app = (rec.get("app", "") or "").casefold()
        if cached_app and current_app and cached_app != current_app:
            return None
        current_title = _window_focus_title_norm(_window_text(target_hwnd))
        cached_title = _window_focus_title_norm(rec.get("window_title", "") or "")
        if cached_title and current_title and cached_title != current_title:
            return None
        if not _focus_belongs_to_window(obj, target_hwnd):
            return None
        if not _focus_hierarchy_object_is_leaf(obj):
            return None
        if not _restore_object_is_meaningful(obj):
            return None
        # Touch a few provider-backed properties now. A stale Chromium/UIA/IA2
        # object commonly raises here; reject it before attempting to focus it.
        getattr(obj, "role", None)
        getattr(obj, "states", None)
    except Exception:
        return None
    return obj


def _focus_hierarchy_request_object_focus(obj):
    """Ask an existing accessibility object to retake real application focus.

    Prefer the object's/provider's own focus API.  Do not call api.setFocusObject
    here: that would only rewrite NVDA's internal cache and could falsely claim
    keyboard focus moved when the application rejected the request.
    """
    if obj is None:
        return False

    setter = getattr(obj, "setFocus", None)
    if callable(setter):
        try:
            setter()
            return True
        except Exception:
            pass

    element = getattr(obj, "UIAElement", None)
    if element is not None:
        try:
            element.setFocus()
            return True
        except Exception:
            pass

    accessible = getattr(obj, "IAccessibleObject", None)
    if accessible is not None:
        try:
            child_id = int(getattr(obj, "IAccessibleChildID", 0) or 0)
            # SELFLAG_TAKEFOCUS = 0x1 from MSAA/IAccessible.
            accessible.accSelect(0x1, child_id)
            return True
        except Exception:
            pass
    return False


def _focus_hierarchy_restore_cached_descendant(state, generation, schedule_func, attempt=0):
    """Restore a cached real leaf only while the target is still container-only."""
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return
    if state.get("phase") == "focus_delivered":
        state["descendant_restore_pending"] = False
        return

    # Ignore callbacks belonging to a transaction that has already been replaced.
    if state is not _alt_tab_state and state is not _window_focus_state:
        return

    target = int(state.get("target_hwnd", 0) or 0)
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0
    if not target or foreground != target:
        state["descendant_restore_pending"] = False
        state["descendant_restore_done"] = True
        return

    try:
        current = api.getFocusObject()
    except Exception:
        current = None

    if current is not None and _focus_belongs_to_window(current, target):
        if _focus_hierarchy_object_is_leaf(current):
            state["descendant_restore_pending"] = False
            state["descendant_restore_done"] = True
            _focus_hierarchy_capture_current_object(
                state,
                source="natural descendant focus won restore race",
                expected_generation=generation,
            )
            core.callLater(0, schedule_func, generation)
            return
    elif attempt < FOCUS_DESCENDANT_RESTORE_MAX_ATTEMPTS:
        core.callLater(
            FOCUS_DESCENDANT_RESTORE_RETRY_MS,
            _focus_hierarchy_restore_cached_descendant,
            state,
            generation,
            schedule_func,
            attempt + 1,
        )
        return

    cached = _focus_hierarchy_cached_descendant(target)
    if cached is None:
        state["descendant_restore_pending"] = False
        state["descendant_restore_done"] = True
        core.callLater(0, schedule_func, generation)
        return

    state["descendant_restore_attempts"] = int(attempt) + 1
    requested = _focus_hierarchy_request_object_focus(cached)
    if requested:
        log.info(
            "Requested cached descendant focus restore: generation=%s target=%s attempt=%s focus=%s",
            generation,
            target,
            attempt + 1,
            _focus_object_summary(cached),
        )
    else:
        log.info(
            "Cached descendant had no usable provider focus method: generation=%s target=%s focus=%s",
            generation,
            target,
            _focus_object_summary(cached),
        )
        state["descendant_restore_pending"] = False
        state["descendant_restore_done"] = True
        core.callLater(0, schedule_func, generation)
        return

    if attempt + 1 >= FOCUS_DESCENDANT_RESTORE_MAX_ATTEMPTS:
        # One final verification is useful after the last provider request.
        core.callLater(
            FOCUS_DESCENDANT_RESTORE_RETRY_MS,
            _focus_hierarchy_finish_cached_descendant_restore,
            state,
            generation,
            schedule_func,
            cached,
        )
        return

    core.callLater(
        FOCUS_DESCENDANT_RESTORE_RETRY_MS,
        _focus_hierarchy_restore_cached_descendant,
        state,
        generation,
        schedule_func,
        attempt + 1,
    )


def _focus_hierarchy_finish_cached_descendant_restore(state, generation, schedule_func, cached):
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return
    if state is not _alt_tab_state and state is not _window_focus_state:
        return
    target = int(state.get("target_hwnd", 0) or 0)
    restored = False
    try:
        current = api.getFocusObject()
        restored = bool(
            current is not None
            and _focus_belongs_to_window(current, target)
            and _focus_hierarchy_object_is_leaf(current)
        )
    except Exception:
        restored = False

    state["descendant_restore_pending"] = False
    state["descendant_restore_done"] = True
    if restored:
        _focus_hierarchy_capture_current_object(
            state,
            source="cached descendant focus restored",
            expected_generation=generation,
        )
        log.info(
            "Cached descendant focus restore succeeded: generation=%s target=%s focus=%s",
            generation,
            target,
            _focus_object_summary(api.getFocusObject()),
        )
    else:
        log.info(
            "Cached descendant focus restore unavailable; keeping structural context: generation=%s target=%s cached=%s",
            generation,
            target,
            _focus_object_summary(cached),
        )
    core.callLater(0, schedule_func, generation)


def _focus_hierarchy_maybe_schedule_descendant_restore(state, schedule_func, generation):
    """Start one bounded restore attempt when real focus remains a container."""
    if state is None or state.get("descendant_restore_done"):
        return False
    if state.get("descendant_restore_pending"):
        return True
    target = int(state.get("target_hwnd", 0) or 0)
    if not target or _focus_hierarchy_cached_descendant(target) is None:
        state["descendant_restore_done"] = True
        return False
    try:
        current = api.getFocusObject()
        if (
            current is None
            or not _focus_belongs_to_window(current, target)
            or _focus_hierarchy_object_is_leaf(current)
        ):
            return False
    except Exception:
        return False

    state["descendant_restore_pending"] = True
    context_at = float(state.get("focus_context_at", 0.0) or time.monotonic())
    due_at = context_at + FOCUS_DESCENDANT_RESTORE_DELAY_MS / 1000.0
    delay_ms = max(1, int((due_at - time.monotonic()) * 1000))
    core.callLater(
        delay_ms,
        _focus_hierarchy_restore_cached_descendant,
        state,
        generation,
        schedule_func,
        0,
    )
    log.info(
        "Scheduled cached descendant focus restore: generation=%s target=%s delayMs=%s cached=%s",
        generation,
        target,
        delay_ms,
        _focus_object_summary(_focus_hierarchy_cached_descendant(target)),
    )
    return True



def _focus_hierarchy_native_tree_has_leaf_role(sequence):
    """True when a short native document sequence reaches a specific item."""
    norms = {
        _focus_hierarchy_norm(item)
        for item in _plain_strings(sequence or [])
        if _focus_hierarchy_norm(item)
    }
    leaf_words = {
        "button", "edit", "editable text", "list item", "tree item",
        "menu item", "check box", "checkbox", "radio button", "combo box",
        "link", "tab", "slider", "spin button", "cell", "table cell",
        "separator", "heading", "graphic", "checkbox", "switch",
    }
    return bool(norms & leaf_words)


def _focus_hierarchy_capture_native_document_tree(state, sequence, source="native"):
    """Keep the complete short native descendant presentation for a document.

    This deliberately differs from ``focus_leaf_sequence``.  A browse-mode
    virtual-caret item is often *not* the Windows/NVDA keyboard focus object,
    so the ordinary leaf validator must reject it.  However, NVDA's native
    speech still contains the useful accessibility descendant chain.  When the
    transaction already has a DOCUMENT context, preserve one bounded, tree-like
    native sequence verbatim as a fallback.

    The size bounds are the guard against fresh virtual-buffer/Say-All output:
    a page-sized burst is never accepted here.
    """
    if state is None or not source.startswith("native"):
        return False
    frozen = _freeze_focus_speech_sequence(sequence)
    strings = [item.strip() for item in _plain_strings(frozen) if item and item.strip()]
    if not strings:
        return False
    if len(strings) > FOCUS_HIERARCHY_NATIVE_TREE_MAX_ITEMS:
        return False
    if sum(len(item) for item in strings) > FOCUS_HIERARCHY_NATIVE_TREE_MAX_CHARS:
        return False

    context = list(state.get("focus_context_sequence") or [])
    context_norms = {
        _focus_hierarchy_norm(item)
        for item in _plain_strings(context)
        if _focus_hierarchy_norm(item)
    }
    candidate_norms = [_focus_hierarchy_norm(item) for item in strings]
    if "document" not in context_norms and "document" not in candidate_norms:
        return False

    # DOCUMENT itself seeds the native tree but is not enough to make it
    # deliverable.  A later short native sequence must reach a concrete role.
    stripped = _focus_hierarchy_strip_window_prefix(frozen, int(state.get("target_hwnd", 0) or 0))
    if stripped:
        frozen = stripped
        strings = [item.strip() for item in _plain_strings(frozen) if item and item.strip()]
        candidate_norms = [_focus_hierarchy_norm(item) for item in strings]
    if not strings:
        return False

    is_context_only = bool(candidate_norms) and set(candidate_norms) <= {
        "document", "busy", "main landmark", "form landmark",
        "navigation landmark", "banner landmark", "contentinfo landmark",
        "complementary landmark", "landmark",
    }

    if is_context_only:
        if not state.get("focus_native_tree_sequence"):
            state["focus_native_tree_sequence"] = list(context or frozen)
            state["focus_native_tree_at"] = time.monotonic()
            state["focus_native_tree_source"] = source
        return True

    if not _focus_hierarchy_native_tree_has_leaf_role(frozen):
        return False

    # Keep NVDA's native descendant wording/order intact.  Prefix the already
    # captured document context only when the native sequence does not contain
    # it itself.
    tree = list(frozen)
    tree_norms = {_focus_hierarchy_norm(item) for item in _plain_strings(tree)}
    if context and "document" not in tree_norms:
        tree = list(context) + tree

    current = list(state.get("focus_native_tree_sequence") or [])
    current_plain = _plain_strings(current)
    new_plain = _plain_strings(tree)
    current_key = tuple(_focus_hierarchy_norm(item) for item in current_plain)
    new_key = tuple(_focus_hierarchy_norm(item) for item in new_plain)

    if new_key != current_key:
        # Prefer the richer native presentation.  This allows a later Chromium
        # call such as ``main landmark, form, ..., edit`` to replace an earlier
        # one-word ancestry fragment while preserving the whole final chain.
        if not current or len(new_plain) >= len(current_plain):
            state["focus_native_tree_sequence"] = list(tree)
            state["focus_native_tree_at"] = time.monotonic()
            state["focus_native_tree_source"] = source
            state["focus_native_tree_has_leaf"] = True
            log.info(
                "Accepted native document descendant tree: target=%s source=%s speech=%r",
                state.get("target_hwnd", 0),
                source,
                new_plain,
            )
            return True
    elif not state.get("focus_native_tree_has_leaf"):
        state["focus_native_tree_has_leaf"] = True
        state["focus_native_tree_at"] = time.monotonic()
        return True
    return False



def _focus_hierarchy_render_cached_focus_nodes(nodes, target_hwnd, max_levels=None):
    """Render cached NVDA focus nodes without provider hierarchy traversal.

    ``nodes`` must already be an established focus line (normally
    ``api.getFocusAncestors() + [api.getFocusObject()]``).  Each accessibility
    object is kept as one logical level even when its own focus presentation
    contains multiple speech items.  ``max_levels`` therefore trims by object
    level rather than by speech token.
    """
    target_hwnd = int(target_hwnd or 0)
    if not target_hwnd or not nodes:
        return []

    # Keep only objects which already belong to the selected top-level window.
    # _root_window_handle uses the object's existing HWND plus Win32 GA_ROOT;
    # it does not traverse the accessibility provider hierarchy.
    filtered = []
    for node in list(nodes)[-24:]:
        if node is None:
            continue
        try:
            root_hwnd = int(_root_window_handle(node) or 0)
        except Exception:
            root_hwnd = 0
        if root_hwnd == target_hwnd:
            filtered.append(node)
    if not filtered:
        return []

    title_norm = _focus_hierarchy_norm(_window_text(target_hwnd) or "")
    rendered_levels = []
    total_items = 0
    total_chars = 0

    for node in filtered:
        try:
            sequence = list(
                speech.getObjectSpeech(
                    node,
                    reason=controlTypes.OutputReason.FOCUS,
                )
            )
        except Exception:
            continue
        sequence = _focus_hierarchy_strip_window_prefix(sequence, target_hwnd)
        sequence = _freeze_focus_speech_sequence(sequence)
        strings = [
            item.strip()
            for item in _plain_strings(sequence)
            if isinstance(item, str) and item.strip()
        ]
        if not strings:
            continue
        # One cached ancestry level must stay compact. Long paragraph/page
        # payloads are content, not focus ancestry, and are intentionally skipped.
        if len(strings) > 8 or sum(len(item) for item in strings) > 320:
            continue

        level = []
        level_norms = []
        for value in strings:
            norm = _focus_hierarchy_norm(value)
            if not norm or norm in {"window", "application"}:
                continue
            if title_norm and norm == title_norm:
                continue
            if level_norms and norm == level_norms[-1]:
                continue
            if total_items + len(level) >= FOCUS_HIERARCHY_NATIVE_TREE_MAX_ITEMS:
                break
            projected = total_chars + sum(len(item) for item in level) + len(value)
            if projected > FOCUS_HIERARCHY_NATIVE_TREE_MAX_CHARS:
                break
            level.append(value)
            level_norms.append(norm)

        if not level:
            continue

        rendered_levels.append(level)
        total_items += len(level)
        total_chars += sum(len(item) for item in level)

    if not rendered_levels:
        return []

    if max_levels is not None:
        try:
            level_count = max(1, int(max_levels))
        except Exception:
            level_count = 1
        rendered_levels = rendered_levels[-level_count:]

    result = []
    result_norms = []
    for level in rendered_levels:
        for value in level:
            norm = _focus_hierarchy_norm(value)
            if result_norms and norm == result_norms[-1]:
                continue
            result.append(value)
            result_norms.append(norm)

    if not result:
        return []
    meaningful_descendants = [
        norm for norm in result_norms
        if norm not in {"document", "busy", "window", "application"}
    ]
    if not meaningful_descendants:
        return []
    return result

def _focus_hierarchy_build_full_descendant_tree(obj, target_hwnd, ancestors=None, max_levels=None):
    """Build the full focus tree only from NVDA's established focus cache.

    NVDA's ``setFocusObject`` already computes and stores the complete ancestor
    line in ``globalVars.focusAncestors``.  ``api.getFocusAncestors`` simply
    returns that cache.  Reusing it avoids the v47 regression where Alt+Tab
    synchronously climbed Chromium/UIA ``.parent`` properties on NVDA's main
    thread and triggered watchdog freezes.
    """
    if obj is None:
        return []
    target_hwnd = int(target_hwnd or 0)
    if not target_hwnd:
        return []
    try:
        if int(_root_window_handle(obj) or 0) != target_hwnd:
            return []
    except Exception:
        return []

    if ancestors is None:
        try:
            current_focus = api.getFocusObject()
        except Exception:
            current_focus = None
        # getFocusAncestors is meaningful only for the exact focus object with
        # which NVDA populated the cache. Never pair a raw OS/UIA object with a
        # different cached ancestor line.
        if current_focus is not obj:
            return []
        try:
            ancestors = list(api.getFocusAncestors() or [])
        except Exception:
            ancestors = []

    return _focus_hierarchy_render_cached_focus_nodes(
        list(ancestors or []) + [obj],
        target_hwnd,
        max_levels=max_levels,
    )


def _focus_hierarchy_cache_current_focus_tree(source="focus event"):
    """Cache one complete tree for the current NVDA focus without provider walking."""
    try:
        obj = api.getFocusObject()
    except Exception:
        obj = None
    if obj is None:
        return False
    try:
        target_hwnd = int(_root_window_handle(obj) or 0)
    except Exception:
        target_hwnd = 0
    if not target_hwnd or _alt_tab_is_switcher_hwnd(target_hwnd):
        return False
    if _application_owns_focus_speech(target_hwnd):
        # Re-rendering every cached ancestor still calls live MSAA properties.
        # It is unnecessary for an application-owned boundary and can consume presentation state.
        _focus_descendant_tree_by_window.pop(target_hwnd, None)
        return False
    try:
        ancestors = list(api.getFocusAncestors() or [])
    except Exception:
        ancestors = []
    tree = _focus_hierarchy_build_full_descendant_tree(
        obj,
        target_hwnd,
        ancestors=ancestors,
        max_levels=ALT_TAB_FOCUS_SPOKEN_LEVELS,
    )
    if not tree:
        return False
    try:
        prepared, leaf_sequence, leaf_source = _build_focus_sequence_from_object(obj)
    except Exception:
        prepared, leaf_sequence, leaf_source = False, [], ""
    if not prepared or not leaf_sequence:
        return False

    _focus_descendant_tree_by_window[target_hwnd] = {
        "sequence": list(tree),
        "leaf_key": _focus_hierarchy_sequence_identity(leaf_sequence),
        "window_title": (_window_text(target_hwnd) or "").strip(),
        "source": "%s: %s" % (source, leaf_source),
        "time": time.monotonic(),
    }
    while len(_focus_descendant_tree_by_window) > RESTORE_FOCUS_CACHE_LIMIT:
        oldest = min(
            _focus_descendant_tree_by_window,
            key=lambda hwnd: _focus_descendant_tree_by_window[hwnd].get("time", 0.0),
        )
        _focus_descendant_tree_by_window.pop(oldest, None)
    return True


def _focus_hierarchy_use_matching_cached_window_tree(state, generation, source):
    """Use a previous complete tree only when the fresh leaf proves it still matches."""
    if state is None or state is not _alt_tab_state:
        return False
    if int(state.get("generation", 0) or 0) != int(generation or 0):
        return False
    target_hwnd = int(state.get("target_hwnd", 0) or 0)
    if not target_hwnd:
        return False
    cached = _focus_descendant_tree_by_window.get(target_hwnd)
    if not cached:
        return False
    current_leaf = list(state.get("focus_leaf_sequence") or [])
    if not current_leaf:
        return False
    if _focus_hierarchy_sequence_identity(current_leaf) != cached.get("leaf_key"):
        return False
    cached_title = (cached.get("window_title") or "").strip()
    current_title = (_window_text(target_hwnd) or "").strip()
    if cached_title and current_title and _alt_tab_text_norm(cached_title) != _alt_tab_text_norm(current_title):
        return False
    tree = list(cached.get("sequence") or [])
    if not tree:
        return False

    state["focus_full_descendant_tree_sequence"] = tree
    state["focus_full_descendant_tree_at"] = time.monotonic()
    state["focus_full_descendant_tree_source"] = "%s via matching cached focus tree (%s)" % (
        source,
        cached.get("source", "cached focus"),
    )
    state["focus_full_descendant_tree_final"] = True
    log.info(
        "Reused matching cached Alt+Tab final focus levels: generation=%s target=%s source=%s speech=%r",
        generation,
        target_hwnd,
        state["focus_full_descendant_tree_source"],
        _plain_strings(tree),
    )
    return True


def _focus_hierarchy_capture_alt_tab_full_descendant_tree(state, generation, source="Alt+Tab focus event"):
    """Capture one authoritative tree from NVDA's cached focus ancestry.

    Once a complete tree is captured it is immutable for this Alt+Tab
    transaction.  This prevents repeated expensive reconstruction and, unlike
    v47, never climbs provider ``.parent`` properties.
    """
    if state is None or state is not _alt_tab_state:
        return False
    if int(state.get("generation", 0) or 0) != int(generation or 0):
        return False
    if not state.get("alt_released"):
        return False
    if state.get("focus_full_descendant_tree_sequence"):
        return True
    target_hwnd = int(state.get("target_hwnd", 0) or 0)
    if not target_hwnd:
        return False

    # Fastest path after a fresh OS-focus probe: if this exact leaf matches the
    # last complete tree cached while the window genuinely owned NVDA focus,
    # the full tree can be reused immediately with no ancestry work at all.
    if _focus_hierarchy_use_matching_cached_window_tree(state, generation, source):
        return True

    # Otherwise use only NVDA's currently established focus + ancestor cache.
    # If NVDA has not processed the target gainFocus yet, simply return and let
    # the bounded Alt+Tab retry run; do not query raw UIA parents as a fallback.
    try:
        obj = api.getFocusObject()
    except Exception:
        obj = None
    if obj is None:
        return False
    try:
        if int(_root_window_handle(obj) or 0) != target_hwnd:
            return False
    except Exception:
        return False
    try:
        ancestors = list(api.getFocusAncestors() or [])
    except Exception:
        ancestors = []
    tree = _focus_hierarchy_build_full_descendant_tree(
        obj,
        target_hwnd,
        ancestors=ancestors,
        max_levels=ALT_TAB_FOCUS_SPOKEN_LEVELS,
    )
    if not tree:
        return False

    state["focus_full_descendant_tree_sequence"] = list(tree)
    state["focus_full_descendant_tree_at"] = time.monotonic()
    state["focus_full_descendant_tree_source"] = "%s via NVDA cached focus ancestors" % source
    state["focus_full_descendant_tree_final"] = True
    log.info(
        "Captured Alt+Tab final focus levels from cached ancestry: generation=%s target=%s source=%s speech=%r",
        generation,
        target_hwnd,
        state["focus_full_descendant_tree_source"],
        _plain_strings(tree),
    )

    # Save this exact established tree for a future switch back to the same
    # window; reuse will still require a fresh leaf identity match.
    _focus_hierarchy_cache_current_focus_tree("Alt+Tab established focus")
    return True


def _focus_hierarchy_composed_sequence(state):
    context = list(state.get("focus_context_sequence") or [])
    leaf = list(state.get("focus_leaf_sequence") or [])
    if context and leaf:
        # One speech sequence keeps context -> child deterministic and prevents
        # a late native event from interrupting between the two levels. Add
        # sentence punctuation to the final context string to create a natural
        # synth pause: "Items View, list. <item>" / "document. <control>".
        return _focus_hierarchy_punctuate_context(context) + leaf
    if leaf:
        return leaf
    if context:
        return context
    return list(state.get("focus_weak_sequence") or [])


def _focus_hierarchy_ready(state, not_before, schedule_func, generation):
    """Return the best hierarchy sequence, or schedule another bounded check.

    Alt+Tab release is an explicit user action, so once Alt is up we do not add
    any extra title-gap or leaf-settling latency.  We still wait for a *valid*
    focus candidate to exist; Chromium may not expose its descendant until a
    little after the OS foreground changes.
    """
    if state is _window_focus_state:
        if state.get("policy_focus_cancelled"):
            return []
        policy_sequence = _policy_focus_sequence(state)
        if policy_sequence is not None:
            if not policy_sequence:
                core.callLater(FOCUS_HIERARCHY_RETRY_MS, schedule_func, generation)
            return policy_sequence

    now = time.monotonic()
    immediate_alt_release = bool(
        state is _alt_tab_state
        and state.get("alt_released")
        and state.get("release_immediate_focus")
    )
    if not immediate_alt_release and now < not_before:
        core.callLater(max(1, int((not_before - now) * 1000)), schedule_func, generation)
        return []

    _focus_hierarchy_capture_current_object(
        state,
        source="delivery-time NVDA focus",
        expected_generation=generation,
    )

    # Alt+Tab resolves the cached focus-descendant event, then speaks only its
    # final accessibility-object levels. Do not commit DOCUMENT or an isolated
    # leaf before we have attempted to obtain that authoritative cached chain.
    if state is _alt_tab_state and state.get("alt_released"):
        _focus_hierarchy_capture_alt_tab_full_descendant_tree(
            state,
            generation,
            source="delivery-time Alt+Tab focus",
        )
        full_tree = state.get("focus_full_descendant_tree_sequence") or []
        if full_tree:
            # Cached focus ancestry was already established by NVDA's own
            # focus pipeline.  It is authoritative and needs no synthetic
            # settling delay.  Most importantly, never rebuild it a second time.
            return list(full_tree)

        # A browser DOCUMENT is only the root of the focus event.  Give the
        # provider a bounded chance to publish its active/browse descendant
        # rather than immediately speaking just "document".
        context_norms = {
            _focus_hierarchy_norm(item)
            for item in _plain_strings(state.get("focus_context_sequence") or [])
            if _focus_hierarchy_norm(item)
        }
        if "document" in context_norms:
            released_at = float(state.get("released_at", 0.0) or now)
            wait_until = released_at + ALT_TAB_FULL_DESCENDANT_TREE_WAIT_MS / 1000.0
            if now < wait_until:
                core.callLater(
                    ALT_TAB_FULL_DESCENDANT_TREE_PROBE_MS,
                    schedule_func,
                    generation,
                )
                return []

    leaf = state.get("focus_leaf_sequence") or []
    if leaf:
        if not immediate_alt_release:
            leaf_at = float(state.get("focus_leaf_at", 0.0) or 0.0)
            stable_until = leaf_at + FOCUS_HIERARCHY_LEAF_STABLE_MS / 1000.0
            if now < stable_until:
                core.callLater(max(1, int((stable_until - now) * 1000)), schedule_func, generation)
                return []
        return _focus_hierarchy_composed_sequence(state)

    # If the real keyboard focus remains the document, use the complete short
    # native descendant tree that NVDA generated for its browse-mode caret.
    # Give it a little longer than a normal leaf so successive Chromium ancestry
    # fragments can settle into the richest final native sequence.
    native_tree = state.get("focus_native_tree_sequence") or []
    if native_tree and state.get("focus_native_tree_has_leaf"):
        if not immediate_alt_release:
            tree_at = float(state.get("focus_native_tree_at", 0.0) or 0.0)
            stable_until = tree_at + FOCUS_HIERARCHY_NATIVE_TREE_STABLE_MS / 1000.0
            if now < stable_until:
                core.callLater(max(1, int((stable_until - now) * 1000)), schedule_func, generation)
                return []
        return list(native_tree)

    context = state.get("focus_context_sequence") or []
    if context:
        # If the application has fallen back to a structural container on
        # reactivation, allow one bounded attempt to restore this window's last
        # genuine focused child before committing context-only speech.
        if _focus_hierarchy_maybe_schedule_descendant_restore(state, schedule_func, generation):
            core.callLater(FOCUS_HIERARCHY_RETRY_MS, schedule_func, generation)
            return []
        context_at = float(state.get("focus_context_at", 0.0) or now)
        context_norms = {
            _focus_hierarchy_norm(item)
            for item in _plain_strings(context)
            if _focus_hierarchy_norm(item)
        }
        context_only_ms = (
            FOCUS_HIERARCHY_BUSY_CONTEXT_ONLY_MS
            if "busy" in context_norms
            else FOCUS_HIERARCHY_CONTEXT_ONLY_MS
        )
        context_deadline = max(float(not_before or 0.0), context_at) + context_only_ms / 1000.0
        if now < context_deadline:
            core.callLater(FOCUS_HIERARCHY_RETRY_MS, schedule_func, generation)
            return []
        return _focus_hierarchy_composed_sequence(state)

    # No speech candidate yet. Poll only the current focus; the existing hard
    # transaction timeout remains the ultimate bound.
    core.callLater(FOCUS_HIERARCHY_RETRY_MS, schedule_func, generation)
    return []



def _appmodule_focus_normalizer_module(obj):
    """Return an appModule that explicitly owns provider-specific focus ranking."""
    if obj is None:
        return None
    try:
        module = getattr(obj, "appModule", None)
        owns = getattr(module, "conceptSphereOwnsFocusNormalization", None)
        if module is None or not callable(owns) or not bool(owns()):
            return None
        if not callable(getattr(module, "conceptSphereGetFocusCandidate", None)):
            return None
        return module
    except Exception:
        log.debugWarning("appModule focus-normalizer ownership query failed", exc_info=True)
        return None


def _mark_appmodule_focus_normalizer_active(target, module, token=0):
    """Mark matching transactions so generic provider heuristics stand aside."""
    target = int(target or 0)
    if not target or module is None:
        return

    restore_state = _restore_transaction_for_hwnd(target)
    if restore_state is not None:
        restore_state["appmodule_focus_normalizer_active"] = True
        restore_state["appmodule_focus_module"] = module
        if token:
            restore_state["appmodule_focus_token"] = int(token)

    det_state = _deterministic_restore_state_for_hwnd(target)
    if det_state is not None and det_state.get("phase") == "capturing":
        det_state["appmodule_focus_normalizer_active"] = True
        det_state["appmodule_focus_module"] = module
        if token:
            det_state["appmodule_focus_token"] = int(token)

    alt_state = _alt_tab_state
    if alt_state is not None and alt_state.get("alt_released"):
        bound = int(alt_state.get("target_hwnd", 0) or 0)
        if bound in (0, target):
            alt_state["target_hwnd"] = target
            alt_state["appmodule_focus_normalizer_active"] = True
            alt_state["appmodule_focus_module"] = module
            if token:
                alt_state["appmodule_focus_token"] = int(token)

    window_state = _window_focus_state
    if window_state is not None and int(window_state.get("target_hwnd", 0) or 0) == target:
        window_state["appmodule_focus_normalizer_active"] = True
        window_state["appmodule_focus_module"] = module
        if token:
            window_state["appmodule_focus_token"] = int(token)


def _appmodule_focus_transaction_active(target):
    """True only while the global plugin owns an explicit focus restoration.

    AppModule focus providers must never run merely because the user is browsing
    inside an application. This gate is the boundary between restoration-time
    normalization and ordinary native NVDA navigation.
    """
    target = int(target or 0)
    if not target:
        return False
    if _restore_transaction_for_hwnd(target) is not None:
        return True
    if _deterministic_restore_state_for_hwnd(target) is not None:
        return True
    state = _alt_tab_state
    if state is not None and state.get("alt_released") and int(state.get("target_hwnd", 0) or 0) in (0, target):
        return True
    state = _window_focus_state
    if state is not None and int(state.get("target_hwnd", 0) or 0) == target:
        return True
    # Startup restoration predates the generic restore transaction objects and
    # uses its own speech guard. Permit provider help only for the actual current
    # foreground while that short-lived guard is active.
    if _startup_speech_guard_active():
        try:
            return int(winUser.getForegroundWindow() or 0) == target
        except Exception:
            return False
    return False


def _appmodule_candidate_identity(obj, sequence, target):
    """One semantic leaf on a native control, independent of MSAA wrappers."""
    return (
        int(target or 0),
        int(getattr(obj, "processID", 0) or 0),
        int(getattr(obj, "windowHandle", 0) or 0),
        _focus_hierarchy_sequence_identity(sequence),
    )


def _appmodule_alt_tab_candidate_repeated(state, obj, sequence, target):
    identity = _appmodule_candidate_identity(obj, sequence, target)
    if identity == state.get("appmodule_focus_candidate_identity"):
        # Do not restart the settle timer for an identical pending observation.
        return True
    if identity in state.get("appmodule_focus_delivered_identities", set()):
        # Invalidate any different pending candidate on a return to the already
        # presented leaf, without forgetting what this transition has spoken.
        state["appmodule_focus_candidate_token"] = int(state.get("appmodule_focus_candidate_token", 0) or 0) + 1
        state["appmodule_focus_candidate_identity"] = identity
        state["appmodule_focus_candidate_sequence"] = list(sequence)
        state["appmodule_focus_candidate_obj"] = obj
        state["appmodule_focus_candidate_object_key"] = _native_focus_object_key(obj, target)
        state["appmodule_focus_candidate_delivered"] = True
        state["appmodule_focus_normalizer_active"] = True
        return True
    state["appmodule_focus_candidate_identity"] = identity
    return False


def _deliver_appmodule_native_focus_candidate(kind, generation, candidate_token=0):
    """Deliver one appModule-normalized candidate inside a native handoff."""
    if kind == "minitray":
        state = _deterministic_restore_state
        if (
            state is None
            or int(state.get("generation", 0) or 0) != int(generation)
            or state.get("phase") != "capturing"
            or state.get("appmodule_focus_candidate_delivered")
        ):
            return
        try:
            foreground = int(winUser.getForegroundWindow() or 0)
        except Exception:
            foreground = 0
        if foreground != int(state.get("hwnd", 0) or 0):
            return
        sequence = list(state.get("appmodule_focus_candidate_sequence") or [])
        if not sequence:
            return
        target = int(state.get("hwnd", 0) or 0)
        # Native MiniTray focus speech passes through the narrow PowerShell prompt
        # deduper below, but appModule-normalized delivery used to bypass it and
        # could therefore repeat the exact same ``terminal, PS ...>`` utterance.
        # Reuse that same prompt-only guard here; it deliberately does not apply
        # broad terminal speech deduplication, so live console output is preserved.
        if _alt_tab_or_minitray_filter_repeated_terminal_prompt(
            state, sequence, target, "minitray appModule"
        ):
            state["appmodule_focus_candidate_delivered"] = True
            log.info(
                "Suppressed appModule-normalized MiniTray focus because the "
                "PowerShell prompt was already presented natively: "
                "generation=%s target=%s source=%s speech=%r",
                generation,
                target,
                state.get("appmodule_focus_candidate_source", ""),
                _plain_strings(sequence),
            )
            return
        _minitray_native_restore_discard_structural(state, "appModule normalized focus ready")
        _minitray_native_restore_speak_title(state, "appModule normalized focus")
        state["appmodule_focus_candidate_delivered"] = True
        _minitray_native_restore_note_focus_speech(state, sequence)
        log.info(
            "Delivered appModule-normalized MiniTray focus: generation=%s source=%s speech=%r",
            generation,
            state.get("appmodule_focus_candidate_source", ""),
            _plain_strings(sequence),
        )
        _orig_speak(sequence)
        return

    if kind == "alt-tab":
        state = _alt_tab_state
        if (
            state is None
            or int(state.get("generation", 0) or 0) != int(generation)
            or not state.get("alt_released")
            or (
                candidate_token
                and int(state.get("appmodule_focus_candidate_token", 0) or 0)
                != int(candidate_token)
            )
            or state.get("appmodule_focus_candidate_delivered")
        ):
            return
        target = int(state.get("target_hwnd", 0) or 0)
        try:
            foreground = int(winUser.getForegroundWindow() or 0)
        except Exception:
            foreground = 0
        if not target or foreground != target:
            return
        sequence = list(state.get("appmodule_focus_candidate_sequence") or [])
        if not sequence:
            return
        # The native Alt+Tab speech path already records the first PowerShell
        # prompt in ``terminal_prompt_recent``.  AppModule focus recovery is a
        # fallback for providers that fail to expose that prompt, so do not speak
        # it a second time when native NVDA has just presented the same prompt.
        if _alt_tab_or_minitray_filter_repeated_terminal_prompt(
            state, sequence, target, "alt-tab appModule"
        ):
            state["appmodule_focus_candidate_delivered"] = True
            log.info(
                "Suppressed appModule-normalized Alt+Tab focus because the "
                "PowerShell prompt was already presented natively: "
                "generation=%s target=%s source=%s speech=%r",
                generation,
                target,
                state.get("appmodule_focus_candidate_source", ""),
                _plain_strings(sequence),
            )
            return
        prepared = _focus_policy_call("prepare_native_focus_delivery", state, sequence)
        if prepared is not None:
            if not prepared:
                return
            sequence = list(prepared)
        state["appmodule_focus_candidate_delivered"] = True
        state.setdefault("appmodule_focus_delivered_identities", set()).add(
            state.get("appmodule_focus_candidate_identity")
        )
        _alt_tab_note_native_focus_speech(state, generation, sequence)
        log.info(
            "Delivered appModule-normalized Alt+Tab focus: generation=%s target=%s source=%s speech=%r",
            generation,
            target,
            state.get("appmodule_focus_candidate_source", ""),
            _plain_strings(sequence),
        )
        _orig_speak(sequence)


def _alt_tab_supersede_stale_appmodule_focus(state, obj, generation):
    """Let a newer real gainFocus replace an earlier appModule candidate."""
    if state is None or obj is None:
        return False
    candidate = state.get("appmodule_focus_candidate_obj")
    if candidate is None:
        return False
    target = int(state.get("target_hwnd", 0) or 0)
    current_key = _native_focus_object_key(obj, target)
    candidate_key = state.get("appmodule_focus_candidate_object_key")
    if candidate_key is None:
        candidate_key = _native_focus_object_key(candidate, target)
    if current_key is not None and candidate_key == current_key:
        return False
    if _focus_policy_call("preserve_candidate", state, obj, current_key, candidate_key, default=False):
        return False

    state["appmodule_focus_candidate_identity"] = None
    state["appmodule_focus_candidate_token"] = int(
        state.get("appmodule_focus_candidate_token", 0) or 0
    ) + 1
    old_source = state.get("appmodule_focus_candidate_source", "")
    state["appmodule_focus_candidate_sequence"] = []
    state["appmodule_focus_candidate_source"] = ""
    state["appmodule_focus_candidate_obj"] = None
    state["appmodule_focus_candidate_object_key"] = None
    state["appmodule_focus_candidate_delivered"] = False
    state["appmodule_focus_normalizer_active"] = False
    state["appmodule_focus_module"] = None
    log.info(
        "Superseded stale Alt+Tab appModule focus candidate with real gainFocus: "
        "generation=%s target=%s oldSource=%s oldObject=%s newObject=%s",
        generation,
        target,
        old_source,
        _focus_object_summary(candidate),
        _focus_object_summary(obj),
    )
    return True


def _accept_appmodule_focus_result(module, default_obj, target, result, source):
    if module is None or not isinstance(result, dict):
        return False
    target = int(target or 0)
    token = int(result.get("token", 0) or 0)
    _mark_appmodule_focus_normalizer_active(target, module, token)

    leaf = list(result.get("leaf_sequence") or [])
    context = list(result.get("context_sequence") or [])
    candidate_obj = result.get("obj") or default_obj
    accepted = False
    if leaf and candidate_obj is not None:
        accepted = submitAppModuleFocusCandidate(
            candidate_obj,
            leaf,
            context_sequence=context,
            source=result.get("source") or source,
        )

    poll_ms = int(result.get("poll_ms", 0) or 0)
    if poll_ms > 0 and _appmodule_focus_transaction_active(target):
        core.callLater(
            max(1, min(poll_ms, 500)),
            _poll_appmodule_focus_candidate,
            module,
            candidate_obj or default_obj,
            target,
            token,
            source,
        )
    return accepted


def _poll_appmodule_focus_candidate(module, default_obj, target, token, source):
    if not _appmodule_focus_transaction_active(target):
        return
    getter = getattr(module, "conceptSphereGetFocusCandidate", None)
    if not callable(getter):
        return
    try:
        result = getter(target_hwnd=int(target or 0), token=int(token or 0))
    except Exception:
        log.debugWarning("appModule focus candidate poll failed", exc_info=True)
        return
    _accept_appmodule_focus_result(module, default_obj, target, result, source)


def _notify_appmodule_focus_event(obj, source):
    """Consult an appModule normalizer only inside a live focus transaction.

    v85 invoked provider hooks for ordinary browser navigation as well, allowing
    Edge browse movement to create focus-normalization sessions and blur the
    distinction between system focus, navigator/review object, and virtual caret.
    Outside startup/Alt+Tab/MiniTray/window-focus restoration, native NVDA owns
    focus and browse presentation completely.
    """
    module = _appmodule_focus_normalizer_module(obj)
    if module is None:
        return False
    try:
        target = int(_root_window_handle(obj) or 0)
    except Exception:
        target = 0
    if not target or not _appmodule_focus_transaction_active(target):
        return False
    _mark_appmodule_focus_normalizer_active(target, module)
    hook = getattr(module, "conceptSphereObserveFocusEvent", None)
    if not callable(hook):
        return True
    try:
        result = hook(obj, source=source)
    except Exception:
        log.debugWarning("appModule focus-event normalizer failed", exc_info=True)
        return True
    _accept_appmodule_focus_result(module, obj, target, result, source)
    return True


def _notify_focused_appmodule_focus_speech(sequence, source="native speech"):
    """Feed native speech to a provider only during a live focus transaction."""
    try:
        obj = api.getFocusObject()
    except Exception:
        obj = None
    module = _appmodule_focus_normalizer_module(obj)
    if module is None:
        return False
    try:
        target = int(_root_window_handle(obj) or 0)
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        target = foreground = 0
    if (
        not target
        or foreground != target
        or not _appmodule_focus_transaction_active(target)
    ):
        return False
    _mark_appmodule_focus_normalizer_active(target, module)
    hook = getattr(module, "conceptSphereObserveFocusSpeech", None)
    if not callable(hook):
        return True
    try:
        result = hook(obj, sequence, source=source)
    except Exception:
        log.debugWarning("appModule focus-speech normalizer failed", exc_info=True)
        return True
    _accept_appmodule_focus_result(module, obj, target, result, source)
    return True


def submitAppModuleFocusCandidate(obj, leaf_sequence, context_sequence=None, source="appModule"):
    """Submit an appModule-resolved focused leaf to an active focus transaction.

    This is intentionally application-agnostic. AppModules may resolve provider-
    specific focus details (for example a terminal prompt) and mark that result
    authoritative without teaching the global plugin about the application.
    """
    if obj is None:
        return False
    try:
        target = int(_root_window_handle(obj) or 0)
    except Exception:
        target = 0
    if not target:
        return False

    if _native_nvda_dialog_handling_active(target):
        log.info(
            "Ignored appModule focus candidate for native-NVDA dialog: "
            "target=%s source=%s",
            target,
            source,
        )
        return False

    frozen_leaf = _freeze_focus_speech_sequence(list(leaf_sequence or []))
    if not frozen_leaf or not _focus_sequence_is_meaningful(frozen_leaf):
        return False
    frozen_context = _freeze_focus_speech_sequence(list(context_sequence or []))

    restore_state = _restore_transaction_for_hwnd(target)
    if restore_state is not None and restore_state.get("phase") in {"settling", "ready"}:
        combined = list(frozen_context) + list(frozen_leaf)
        restore_state["appmodule_focus_normalizer_active"] = True
        restore_state["captured_focus_score"] = 1000000
        restore_state["captured_focus_object"] = obj
        restore_state["captured_focus_sequence"] = combined
        restore_state["captured_focus_signature"] = _restore_focus_signature(obj)
        restore_state["captured_focus_source"] = "appModule normalized: %s" % source
        restore_state["captured_focus_summary"] = _focus_object_summary(obj)
        restore_state["captured_context_included"] = True
        log.info(
            "Accepted appModule-normalized queued MiniTray focus candidate: "
            "target=%s source=%s speech=%r",
            target, source, _plain_strings(combined),
        )
        return True

    det_state = _deterministic_restore_state_for_hwnd(target)
    if (
        det_state is not None
        and det_state.get("phase") == "capturing"
        and det_state.get("native_focus_passthrough")
    ):
        combined = list(frozen_context) + list(frozen_leaf)
        det_state["appmodule_focus_normalizer_active"] = True
        det_state["appmodule_focus_candidate_sequence"] = combined
        det_state["appmodule_focus_candidate_source"] = source
        det_state["appmodule_focus_candidate_obj"] = obj
        generation = int(det_state.get("generation", 0) or 0)
        log.info(
            "Accepted appModule-normalized native MiniTray focus candidate: "
            "target=%s source=%s speech=%r",
            target, source, _plain_strings(combined),
        )
        core.callLater(0, _deliver_appmodule_native_focus_candidate, "minitray", generation)
        return True

    alt_state = _alt_tab_state
    if (
        alt_state is not None
        and alt_state.get("alt_released")
        and alt_state.get("native_focus_passthrough")
        and int(alt_state.get("target_hwnd", 0) or 0) in (0, target)
    ):
        try:
            foreground = int(winUser.getForegroundWindow() or 0)
        except Exception:
            foreground = 0
        if foreground == target:
            alt_state["target_hwnd"] = target
            # Retain the already-resolved target appModule for pre-dispatch input
            # observation. During the first key after Alt+Tab, api.getFocusObject()
            # can still transiently point at Task Switching even though this target
            # appModule has already resolved the real foreground focus.
            try:
                alt_state["focus_app_module"] = getattr(obj, "appModule", None)
            except Exception:
                alt_state["focus_app_module"] = None
            combined = list(frozen_context) + list(frozen_leaf)
            if _appmodule_alt_tab_candidate_repeated(alt_state, obj, combined, target):
                return True
            alt_state["appmodule_focus_normalizer_active"] = True
            alt_state["appmodule_focus_candidate_sequence"] = combined
            alt_state["appmodule_focus_candidate_source"] = source
            alt_state["appmodule_focus_candidate_obj"] = obj
            alt_state["appmodule_focus_candidate_object_key"] = _native_focus_object_key(
                obj, target
            )
            alt_state["appmodule_focus_candidate_delivered"] = False
            alt_state["appmodule_focus_candidate_token"] = int(
                alt_state.get("appmodule_focus_candidate_token", 0) or 0
            ) + 1
            candidate_token = int(alt_state["appmodule_focus_candidate_token"])
            generation = int(alt_state.get("generation", 0) or 0)
            log.info(
                "Accepted appModule-normalized native Alt+Tab focus candidate: "
                "target=%s source=%s speech=%r",
                target, source, _plain_strings(combined),
            )
            core.callLater(
                ALT_TAB_APPMODULE_FOCUS_SETTLE_MS,
                _deliver_appmodule_native_focus_candidate,
                "alt-tab",
                generation,
                candidate_token,
            )
            return True

    state = None
    schedule = None
    generation = 0
    window_state = _window_focus_state
    if (
        window_state is not None
        and int(window_state.get("target_hwnd", 0) or 0) == target
        and window_state.get("phase") != "focus_delivered"
    ):
        state = window_state
        generation = int(state.get("generation", 0) or 0)
        schedule = _window_focus_try_deliver
    else:
        alt_state = _alt_tab_state
        if (
            alt_state is not None
            and alt_state.get("alt_released")
            and alt_state.get("phase") != "focus_delivered"
            and int(alt_state.get("target_hwnd", 0) or 0) in (0, target)
        ):
            try:
                if int(winUser.getForegroundWindow() or 0) != target:
                    return False
            except Exception:
                return False
            alt_state["target_hwnd"] = target
            state = alt_state
            generation = int(state.get("generation", 0) or 0)
            schedule = _alt_tab_try_deliver_focus

    if state is None:
        return False

    now = time.monotonic()
    if frozen_context:
        stripped_context = _focus_hierarchy_strip_window_prefix(frozen_context, target)
        if stripped_context:
            state["focus_context_sequence"] = list(stripped_context)
            state["focus_context_at"] = now

    # AppModule-resolved focus is authoritative for this target. Give it a score
    # beyond ordinary native/object candidates so later provider scaffolding cannot
    # replace it before the deterministic transaction is delivered.
    state["appmodule_focus_normalizer_active"] = True
    state["focus_leaf_sequence"] = list(frozen_leaf)
    state["focus_leaf_object_key"] = _native_focus_object_key(obj, target)
    state["focus_leaf_score"] = 1000000
    state["focus_leaf_at"] = now
    state["focus_leaf_source"] = "appModule authoritative: %s" % source
    state["focus_last_source"] = state["focus_leaf_source"]
    try:
        state["focus_app_module"] = getattr(obj, "appModule", None)
    except Exception:
        state["focus_app_module"] = None
    log.info(
        "Accepted authoritative appModule focus candidate: target=%s source=%s context=%r leaf=%r",
        target, source, _plain_strings(state.get("focus_context_sequence") or []),
        _plain_strings(frozen_leaf),
    )
    if schedule is not None:
        core.callLater(0, schedule, generation)
    return True


def _focused_appmodule_hook(name):
    """Return an optional ConceptSphere extension hook from the focused appModule."""
    try:
        obj = api.getFocusObject()
        module = getattr(obj, "appModule", None) if obj is not None else None
        hook = getattr(module, name, None) if module is not None else None
        return hook if callable(hook) else None
    except Exception:
        return None


def _notify_focused_appmodule_input_gesture(gesture):
    hook = _focused_appmodule_hook("conceptSphereObserveInputGesture")
    if hook is None:
        return False
    try:
        return bool(hook(gesture))
    except Exception:
        log.debugWarning("Focused appModule input extension failed", exc_info=True)
        return False


def _notify_alt_tab_target_appmodule_input_gesture(gesture):
    """Notify the resolved Alt+Tab target appModule before transaction teardown.

    The first real key after Alt release can arrive while NVDA's cached focus is
    still Task Switching.  If an appModule already submitted a focus candidate,
    use that exact module instead of re-resolving it through api.getFocusObject().
    This is application-agnostic and performs no accessibility-tree traversal.
    Returns True only when a target hook was actually called.
    """
    state = _alt_tab_state
    if state is None or not state.get("alt_released"):
        return False
    module = state.get("focus_app_module")
    hook = getattr(module, "conceptSphereObserveInputGesture", None) if module is not None else None
    if not callable(hook):
        return False
    try:
        hook(gesture)
        log.info(
            "Notified resolved Alt+Tab target appModule before transaction teardown: "
            "generation=%s module=%s",
            state.get("generation", 0),
            getattr(module, "appName", type(module).__name__),
        )
        return True
    except Exception:
        log.debugWarning("Alt+Tab target appModule input extension failed", exc_info=True)
        return False


def _notify_focused_appmodule_speech(sequence):
    hook = _focused_appmodule_hook("conceptSphereObserveSpeech")
    if hook is None:
        return False
    try:
        return bool(hook(sequence))
    except Exception:
        log.debugWarning("Focused appModule speech extension failed", exc_info=True)
        return False


def _notify_focused_appmodule_physical_ctrl_cancel_speech():
    """Let the focused appModule protect the Ctrl that triggered a focus handoff.

    This hook is intentionally separate from conceptSphereShouldSuppressCancelSpeech.
    It is consulted only while Ctrl is physically down, before the global plugin's
    ordinary "Ctrl always stops speech" rule.  AppModules must keep the guard
    narrowly bounded to the same held Ctrl and release it as soon as Ctrl goes up.
    """
    hook = _focused_appmodule_hook(
        "conceptSphereShouldSuppressPhysicalCtrlCancelSpeech"
    )
    if hook is None:
        return False
    try:
        return bool(hook())
    except Exception:
        log.debugWarning(
            "Focused appModule physical-Ctrl cancel-speech extension failed",
            exc_info=True,
        )
        return False


def _notify_focused_appmodule_cancel_speech():
    """Let the focused appModule narrowly protect an in-progress utterance.

    The global plugin stays application-neutral: an appModule may request this
    only for a short, explicitly armed transaction.  No accessibility object is
    queried here beyond resolving the already-focused appModule.
    """
    hook = _focused_appmodule_hook("conceptSphereShouldSuppressCancelSpeech")
    if hook is None:
        return False
    try:
        return bool(hook())
    except Exception:
        log.debugWarning(
            "Focused appModule cancel-speech extension failed",
            exc_info=True,
        )
        return False


def _finish_alt_tab_transaction(generation, reason):
    global _alt_tab_state
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    _release_focus_transition_vbuf_guard(state, reason)
    log.info(
        "Alt+Tab transaction ended: generation=%s reason=%s phase=%s "
        "suppressedSpeech=%s suppressedCancel=%s",
        generation,
        reason,
        state.get("phase"),
        state.get("suppressed_speech", 0),
        state.get("suppressed_cancel", 0),
    )
    _alt_tab_state = None


def _alt_tab_arm_focus_timeout(generation):
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if state.get("focus_timeout_armed"):
        return
    state["focus_timeout_armed"] = True
    core.callLater(ALT_TAB_FOCUS_CAPTURE_HARD_MS, _alt_tab_focus_timeout, generation)



def _alt_tab_is_chromium_structural_focus(obj):
    """Return True for a broad Chromium object that may be only transient focus.

    This deliberately uses only the focused object's role and the already-known
    top-level window class. It never climbs ``.parent`` and therefore cannot
    reintroduce the synchronous Chromium/UIA traversal stall fixed earlier.
    """
    if obj is None:
        return False
    try:
        root = int(_root_window_handle(obj) or 0)
    except Exception:
        root = 0
    if not root:
        return False
    try:
        root_class = (_window_class_name(root) or "").casefold()
    except Exception:
        root_class = ""
    if root_class != "chrome_widgetwin_1":
        return False
    try:
        role = obj.role
    except Exception:
        role = None
    Role = getattr(controlTypes, "Role", None)
    if Role is None:
        return False
    structural = {
        getattr(Role, name, None)
        for name in ("SECTION", "DOCUMENT", "GROUPING", "LANDMARK")
    }
    structural.discard(None)
    return role in structural


def _alt_tab_clear_structural_hold(state):
    state["native_structural_focus_pending"] = False
    state["native_structural_focus_obj"] = None
    state["native_structural_focus_started_at"] = 0.0
    state["native_structural_held_speech"] = None
    state["native_structural_hold_token"] = int(
        state.get("native_structural_hold_token", 0) or 0
    ) + 1


def _alt_tab_discard_held_structural_speech(state, generation, reason):
    held = state.get("native_structural_held_speech")
    if held is not None:
        state["suppressed_speech"] = int(state.get("suppressed_speech", 0) or 0) + 1
        try:
            held_sequence = held[0]
        except Exception:
            held_sequence = []
        log.info(
            "Discarded transient Chromium structural Alt+Tab focus speech: "
            "generation=%s reason=%s speech=%r",
            generation,
            reason,
            _plain_strings(held_sequence),
        )
    _alt_tab_clear_structural_hold(state)


def _alt_tab_release_held_structural_speech(generation, token):
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return
    if int(state.get("native_structural_hold_token", 0) or 0) != int(token):
        return
    held = state.get("native_structural_held_speech")
    if held is None:
        _alt_tab_clear_structural_hold(state)
        return
    sequence, args, kwargs = held
    _alt_tab_clear_structural_hold(state)
    log.info(
        "Released settled Chromium structural Alt+Tab focus speech unchanged: "
        "generation=%s speech=%r",
        generation,
        _plain_strings(sequence),
    )
    _alt_tab_note_native_focus_speech(state, generation, sequence)
    _orig_speak(sequence, *args, **kwargs)


def _alt_tab_arm_structural_focus_settle(state, generation, obj):
    # A newer focus event supersedes any unresolved structural candidate. If its
    # speech had already been held, that speech belonged to the older temporary
    # object and must not be replayed.
    if state.get("native_structural_focus_pending"):
        _alt_tab_discard_held_structural_speech(
            state,
            generation,
            "superseded by newer structural focus event",
        )
    state["native_structural_focus_pending"] = True
    state["native_structural_focus_obj"] = obj
    state["native_structural_focus_started_at"] = time.monotonic()
    state["native_structural_held_speech"] = None
    state["native_structural_hold_token"] = int(
        state.get("native_structural_hold_token", 0) or 0
    ) + 1
    log.info(
        "Holding first Chromium structural Alt+Tab focus utterance for settle: "
        "generation=%s holdMs=%s object=%s",
        generation,
        ALT_TAB_CHROMIUM_STRUCTURAL_HOLD_MS,
        _focus_object_summary(obj),
    )


def _alt_tab_note_nonstructural_focus_event(state, generation, obj):
    if not state.get("native_structural_focus_pending"):
        return
    _alt_tab_discard_held_structural_speech(
        state,
        generation,
        "superseded by descendant/non-structural gainFocus: %s" % _focus_object_summary(obj),
    )


def _alt_tab_maybe_hold_structural_speech(state, generation, sequence, args, kwargs):
    """Hold only the first utterance generated after transient structural focus.

    If NVDA emits any later native focus utterance before the short hold expires,
    the held first utterance is treated as the temporary structural object's
    presentation and discarded. The later utterance is passed through unchanged.
    If no later utterance appears, the held utterance is released unchanged.
    """
    if not state.get("native_structural_focus_pending"):
        return False

    held = state.get("native_structural_held_speech")
    if held is None:
        frozen = list(sequence)
        saved_args = tuple(args)
        saved_kwargs = dict(kwargs)
        state["native_structural_held_speech"] = (frozen, saved_args, saved_kwargs)
        token = int(state.get("native_structural_hold_token", 0) or 0)
        log.info(
            "Held first Chromium structural Alt+Tab focus speech: "
            "generation=%s holdMs=%s speech=%r",
            generation,
            ALT_TAB_CHROMIUM_STRUCTURAL_HOLD_MS,
            _plain_strings(frozen),
        )
        core.callLater(
            ALT_TAB_CHROMIUM_STRUCTURAL_HOLD_MS,
            _alt_tab_release_held_structural_speech,
            generation,
            token,
        )
        return True

    # A second native utterance arrived during the settle window. This is the
    # exact pattern observed when Chromium first focuses a huge SECTION and then
    # establishes the real browse/focus presentation a few milliseconds later.
    _alt_tab_discard_held_structural_speech(
        state,
        generation,
        "subsequent native focus utterance arrived during structural settle",
    )
    return False



def _native_focus_repeat_tokens(sequence):
    """Return compact normalized text tokens for one native focus utterance."""
    tokens = []
    for item in _plain_strings(sequence):
        norm = _alt_tab_text_norm(item)
        if norm:
            tokens.append(norm)
    return tuple(tokens)


def _native_focus_repeat_matches(current, previous):
    """True when *current* is a short re-presentation of *previous*.

    Keep the first native focus presentation and reject only exact repeats,
    suffix echoes, tiny role/name reversals, and final name-only echoes.
    """
    if not current or not previous:
        return False
    if current == previous:
        return True
    if len(current) <= len(previous) and previous[-len(current):] == current:
        return True
    if len(current) <= 3 and len(current) <= len(previous):
        tail = previous[-len(current):]
        if sorted(current) == sorted(tail):
            return True
    if len(current) == 1 and current[0] in previous[-3:]:
        return True
    return False


def _native_focus_object_key(obj, target_hwnd=0):
    """Build a cheap same-focus identity without walking accessibility parents."""
    if obj is None:
        return None
    try:
        root = int(_root_window_handle(obj) or 0)
    except Exception:
        root = 0
    target_hwnd = int(target_hwnd or 0)
    if target_hwnd and root and root != target_hwnd:
        return None
    try:
        hwnd = int(getattr(obj, 'windowHandle', 0) or 0)
    except Exception:
        hwnd = 0
    try:
        role = getattr(obj, 'role', None)
        role_key = int(role)
    except Exception:
        role_key = str(getattr(obj, 'role', '') or '')
    name = _alt_tab_text_norm(getattr(obj, 'name', '') or '')
    child_id = None
    for attr in ('IAccessibleChildID', 'IA2UniqueID', 'windowControlID'):
        try:
            value = getattr(obj, attr, None)
        except Exception:
            value = None
        if value not in (None, ''):
            try:
                child_id = int(value)
            except Exception:
                child_id = str(value)
            break
    return (root or target_hwnd, hwnd, role_key, child_id, name)


def _native_focus_current_object(target_hwnd):
    try:
        obj = api.getFocusObject()
    except Exception:
        return None
    try:
        if int(_root_window_handle(obj) or 0) != int(target_hwnd or 0):
            return None
    except Exception:
        return None
    return obj


def _native_focus_repeat_excluded(sequence, focus_obj, target_hwnd):
    """Keep volatile/non-focus feedback outside the generic repeat filter."""
    class_name = _window_class_name(int(target_hwnd or 0)).casefold()
    if class_name in {'consolewindowclass', 'cascadia_hosting_window_class'}:
        return True

    try:
        role = getattr(focus_obj, 'role', None)
    except Exception:
        role = None
    excluded_roles = {
        value for value in (
            getattr(controlTypes.Role, 'TERMINAL', None),
            getattr(controlTypes.Role, 'PROGRESSBAR', None),
            getattr(controlTypes.Role, 'STATUSBAR', None),
            getattr(controlTypes.Role, 'ACTIVITYINDICATOR', None),
            getattr(controlTypes.Role, 'ALERT', None),
        ) if value is not None
    }
    if role in excluded_roles:
        return True

    # Typed-character and special callback sequences are not focus
    # presentations and must never enter the repeat history.
    command_names = {type(item).__name__ for item in sequence if not isinstance(item, str)}
    if command_names.intersection({'CharacterModeCommand', 'EndUtteranceCommand'}):
        return True

    tokens = _native_focus_repeat_tokens(sequence)
    volatile_words = {'progress bar', 'status bar', 'notification', 'alert'}
    if any(token in volatile_words for token in tokens):
        return True
    if any(re.search(r'\b\d{1,3}\s*%(?:\s|$)', token) for token in tokens):
        return True
    return False


def _native_focus_note_focus_event(state, obj, owner_label):
    """Record one real gainFocus boundary for the cross-application deduper."""
    if not state:
        return
    state['native_focus_event_serial'] = int(
        state.get('native_focus_event_serial', 0) or 0
    ) + 1
    state['native_focus_object_key'] = _native_focus_object_key(
        obj, int(state.get('target_hwnd', state.get('hwnd', 0)) or 0)
    )
    state['native_focus_event_at'] = time.monotonic()


_POWERSHELL_FOCUS_PROMPT_RE = re.compile(r"^\s*PS(?:\s+.+|\s*)>\s*$", re.IGNORECASE)


def _alt_tab_or_minitray_filter_repeated_terminal_prompt(state, sequence, target_hwnd, owner_label):
    """Suppress only an immediate duplicate PowerShell prompt on terminal focus.

    Terminals remain excluded from broad speech deduplication because repeated
    output can be meaningful.  This narrow rule only recognizes an exact ``PS
    ...>`` prompt repeated for the same target during the protected focus handoff.
    """
    if not state:
        return False
    target_hwnd = int(target_hwnd or 0)
    if not target_hwnd:
        return False
    obj = _native_focus_current_object(target_hwnd)
    if not _is_terminal_object(obj):
        return False
    strings = [
        " ".join(value.split()).strip()
        for value in _plain_strings(sequence or [])
        if isinstance(value, str) and value.strip()
    ]
    prompts = [value for value in strings if _POWERSHELL_FOCUS_PROMPT_RE.match(value)]
    if not prompts:
        return False
    prompt = prompts[-1]
    prompt_norm = prompt.casefold()
    now = time.monotonic()
    old_target, old_prompt, old_at = state.get(
        "terminal_prompt_recent", (0, "", 0.0)
    )
    state["terminal_prompt_recent"] = (target_hwnd, prompt_norm, now)
    repeated = (
        int(old_target or 0) == target_hwnd
        and old_prompt == prompt_norm
        and now - float(old_at or 0.0) <= 0.6
    )
    if not repeated:
        return False
    non_prompt = [
        value.casefold() for value in strings
        if value.casefold() != prompt_norm
    ]
    # Suppress the whole utterance only when everything else is generic terminal
    # role/window scaffolding.  Never discard unrelated live terminal output.
    if any(value not in {"terminal", "window"} for value in non_prompt):
        return False
    log.info(
        "Suppressed repeated native PowerShell focus prompt: owner=%s target=%s prompt=%r",
        owner_label, target_hwnd, prompt,
    )
    return True


def _native_focus_should_suppress_immediate_repeat(
    state, sequence, target_hwnd, owner_label
):
    """Suppress a near-immediate repeat only for the same focused object.

    For non-browser applications the repeat must occur in the same gainFocus
    epoch and the focus identity must match. Chromium keeps one compatibility
    fallback because it can emit role/name speech just *before* the matching
    gainFocus callback and the leaf-only echo immediately after it.
    """
    target_hwnd = int(target_hwnd or 0)
    if not state or not target_hwnd:
        return False

    current = _native_focus_repeat_tokens(sequence)
    if not current:
        return False

    focus_obj = _native_focus_current_object(target_hwnd)
    if _native_focus_repeat_excluded(sequence, focus_obj, target_hwnd):
        return False
    current_key = _native_focus_object_key(focus_obj, target_hwnd)
    current_serial = int(state.get('native_focus_event_serial', 0) or 0)
    now = time.monotonic()
    window_s = NATIVE_FOCUS_REPEAT_SUPPRESS_MS / 1000.0
    is_chromium = _window_class_name(target_hwnd).casefold() == 'chrome_widgetwin_1'

    history = []
    for entry in list(state.get('native_recent_focus_speech') or []):
        try:
            if len(entry) >= 4:
                at, tokens, focus_key, focus_serial = entry[:4]
            else:
                at, tokens = entry[:2]
                focus_key, focus_serial = None, 0
            at = float(at)
            tokens = tuple(tokens)
            focus_serial = int(focus_serial or 0)
        except Exception:
            continue
        if now - at <= window_s:
            history.append((at, tokens, focus_key, focus_serial))

    for at, previous, previous_key, previous_serial in reversed(history):
        if not _native_focus_repeat_matches(current, previous):
            continue

        same_focus = bool(
            current_key is not None
            and previous_key is not None
            and current_key == previous_key
            and current_serial == previous_serial
        )
        chromium_compat = bool(is_chromium and not same_focus)
        if not same_focus and not chromium_compat:
            continue

        state['native_recent_focus_speech'] = history
        log.info(
            'Suppressed immediate repeated native focus presentation: '
            'owner=%s generation=%s appClass=%r elapsedMs=%s sameFocus=%s '
            'chromiumCompat=%s current=%r previous=%r',
            owner_label,
            state.get('generation', 0),
            _window_class_name(target_hwnd),
            int(max(0.0, now - at) * 1000),
            same_focus,
            chromium_compat,
            list(current),
            list(previous),
        )
        return True

    history.append((now, current, current_key, current_serial))
    state['native_recent_focus_speech'] = history[-12:]
    return False

def _alt_tab_native_focus_idle_finished(generation, serial):
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if int(state.get("native_focus_serial", 0) or 0) != int(serial):
        return
    if not state.get("native_focus_seen"):
        return
    if state.get("policy_dialog_target") and not state.get("alt_released"):
        # Early dialog events can arrive while the user is still holding Alt.
        # Keep protecting the queued parent title until that switch completes.
        core.callLater(ALT_TAB_NATIVE_FOCUS_IDLE_MS, _alt_tab_native_focus_idle_finished, generation, serial)
        return
    if time.monotonic() < float(state.get("native_focus_idle_until", 0.0) or 0.0):
        remaining = max(1, int((float(state.get("native_focus_idle_until", 0.0)) - time.monotonic()) * 1000))
        core.callLater(remaining, _alt_tab_native_focus_idle_finished, generation, serial)
        return
    _finish_alt_tab_transaction(generation, "native focus announcement idle")



def _alt_tab_chromium_role_label(obj):
    """Return a stable English role label from the focused object itself.

    This intentionally reads only the object already supplied by NVDA.  It does
    not ask NVDA to generate object speech and never walks parents/children.
    """
    if obj is None:
        return ""
    try:
        role = getattr(obj, "role", None)
    except Exception:
        role = None
    role_map = (
        ("BUTTON", "button"),
        ("EDITABLETEXT", "edit"),
        ("LINK", "link"),
        ("CHECKBOX", "check box"),
        ("RADIOBUTTON", "radio button"),
        ("COMBOBOX", "combo box"),
        ("LISTITEM", "list item"),
        ("TREEVIEWITEM", "tree item"),
        ("TAB", "tab"),
        ("MENUITEM", "menu item"),
        ("SLIDER", "slider"),
        ("SPINBUTTON", "spin button"),
        ("TABLE", "table"),
    )
    for attr, label in role_map:
        try:
            if role == getattr(controlTypes.Role, attr, None):
                return label
        except Exception:
            continue
    return ""


def _alt_tab_chromium_is_editable(obj):
    try:
        return getattr(obj, "role", None) == getattr(controlTypes.Role, "EDITABLETEXT", None)
    except Exception:
        return False


def _alt_tab_chromium_context_from_fragments(fragments):
    """Extract only stable native document/landmark context, preserving order."""
    result = []
    seen = set()
    saw_document = False
    landmarks = []
    for fragment in fragments or []:
        for value in fragment or []:
            value = " ".join(str(value or "").split()).strip()
            if not value:
                continue
            norm = value.casefold()
            if norm == "document":
                saw_document = True
                continue
            if norm.endswith(" landmark") or norm == "landmark":
                if norm not in seen:
                    seen.add(norm)
                    landmarks.append(value)
    if saw_document:
        result.append("document")
    result.extend(landmarks)
    return result


def _alt_tab_chromium_cache_context(target_hwnd, title_text, context):
    global _alt_tab_chromium_context_cache
    target_hwnd = int(target_hwnd or 0)
    key = (target_hwnd, _alt_tab_text_norm(title_text or _window_text(target_hwnd)))
    if not target_hwnd or not key[1] or not context:
        return list(context or [])
    old = list(_alt_tab_chromium_context_cache.get(key) or [])
    # Keep the richer native context for this exact top-level window/title.
    # Preserve old order, then append newly observed levels not already known.
    merged = []
    seen = set()
    for value in old + list(context):
        norm = _alt_tab_text_norm(value)
        if norm and norm not in seen:
            seen.add(norm)
            merged.append(value)
    _alt_tab_chromium_context_cache[key] = merged
    if len(_alt_tab_chromium_context_cache) > 64:
        try:
            first_key = next(iter(_alt_tab_chromium_context_cache))
            if first_key != key:
                _alt_tab_chromium_context_cache.pop(first_key, None)
        except Exception:
            pass
    return merged


def _alt_tab_chromium_cached_context(target_hwnd, title_text):
    key = (int(target_hwnd or 0), _alt_tab_text_norm(title_text or _window_text(target_hwnd)))
    return list(_alt_tab_chromium_context_cache.get(key) or [])


def _alt_tab_chromium_editable_extra_tokens(fragments, obj, context, role_label, description):
    """Preserve current editable value/text from native fragments when present."""
    if not _alt_tab_chromium_is_editable(obj):
        return []
    name = ""
    try:
        name = " ".join((getattr(obj, "name", "") or "").split()).strip()
    except Exception:
        name = ""
    name_norm = name.casefold()
    description_norm = (description or "").casefold()
    context_norms = {_alt_tab_text_norm(value) for value in context or []}
    structural = {
        "clickable", "form", "region", "section", "grouping", "window",
        "application", "pane", "list", "list item", "document",
        "main landmark", "form landmark", "navigation landmark", "landmark",
        "edit", "multi line",
    }
    # Use the richest native fragment because it is the one most likely to
    # contain the current line/value.  This is native text already emitted by
    # NVDA, not regenerated object speech.
    candidates = sorted(
        [list(fragment or []) for fragment in fragments or []],
        key=lambda frag: (len(" ".join(frag)), len(frag)),
        reverse=True,
    )
    for fragment in candidates:
        extras = []
        for value in fragment:
            value = " ".join(str(value or "").split()).strip()
            if not value:
                continue
            norm = value.casefold()
            if norm in structural or norm in context_norms:
                continue
            if role_label and norm == role_label.casefold():
                continue
            if description_norm and norm == description_norm:
                continue
            if name_norm and (norm == name_norm or norm in name_norm):
                continue
            extras.append(value)
        if extras:
            return extras
    return []


def _chromium_role_is_document(obj):
    try:
        return getattr(obj, "role", None) == getattr(controlTypes.Role, "DOCUMENT", None)
    except Exception:
        return False


def _chromium_role_is_generic_container(obj):
    """True for Chromium containers that should defer to the virtual-caret leaf.

    Chromium can put system focus on DOCUMENT, LANDMARK, FORM, REGION, SECTION,
    GROUPING, or PANE while NVDA's browse-mode caret is already on a useful
    descendant.  Treat these roles consistently and never walk their parents or
    children synchronously.
    """
    if obj is None:
        return False
    try:
        role = getattr(obj, "role", None)
    except Exception:
        return False
    for attr in (
        "DOCUMENT", "LANDMARK", "FORM", "REGION", "SECTION",
        "GROUPING", "PANE",
    ):
        try:
            enum_value = getattr(controlTypes.Role, attr, None)
            if enum_value is not None and role == enum_value:
                return True
        except Exception:
            continue
    return False


def _chromium_native_descendant_from_fragments(fragments):
    """Return the nearest useful short native browse descendant from Chromium.

    NVDA can emit an entire fresh virtual buffer as one enormous speech fragment
    when there is no saved browse caret.  That is page-load/Say-All-like content,
    not the focused descendant we want to repeat after Alt+Tab/startup.  Reject
    those dumps, strip ancestor enter/exit scaffolding, then prefer the most
    recent semantically complete short leaf.  A role-bearing fragment such as
    ``button, Download file`` beats a later name-only echo, while a short plain
    text fragment remains a fallback when no role-bearing leaf exists.
    """
    ancestor_scaffolding = {
        "document", "window", "application", "pane", "region", "section",
        "grouping", "main landmark", "form landmark", "navigation landmark",
        "landmark", "form", "list",
        "out of form", "out of grouping", "out of list", "out of landmark",
        "out of region", "out of section",
    }
    non_leaf_only = ancestor_scaffolding | {"clickable"}
    semantic_leaf_tokens = {
        "link", "button", "check box", "checkbox", "radio button", "edit",
        "combo box", "list item", "tree item", "tab", "menu item",
        "heading", "graphic", "switch", "spin button", "slider", "separator",
        "table", "row", "cell", "menu button", "toggle button",
    }
    ignored_status = {
        "response complete", "loading", "busy", "processing",
    }

    candidates = []
    all_fragments = list(fragments or [])
    for reverse_index, fragment in enumerate(reversed(all_fragments)):
        values = [
            " ".join(str(value or "").split()).strip()
            for value in fragment or []
            if str(value or "").strip()
        ]
        if not values:
            continue
        joined = " ".join(values)
        if (
            len(values) > CHROMIUM_NATIVE_DESCENDANT_MAX_TOKENS
            or len(joined) > CHROMIUM_NATIVE_DESCENDANT_MAX_CHARS
        ):
            continue

        # Remove only leading/trailing ancestor context. Keep state such as
        # ``clickable`` when it belongs to the leaf itself.
        trimmed = list(values)
        while trimmed and trimmed[0].casefold() in ancestor_scaffolding:
            trimmed.pop(0)
        while trimmed and trimmed[-1].casefold() in ancestor_scaffolding:
            trimmed.pop()
        if not trimmed:
            continue

        norms = [value.casefold() for value in trimmed]
        if len(norms) == 1 and norms[0] in ignored_status:
            continue
        if all(norm in non_leaf_only for norm in norms):
            continue

        role_hits = sum(1 for norm in norms if norm in semantic_leaf_tokens)
        same_page = "same page" in norms
        # Semantically complete leaves outrank name-only echoes. Among equally
        # complete leaves, prefer the newest fragment. Length is only a small
        # tie-breaker so it cannot reward a mini page dump.
        score = (
            role_hits * 10000
            + (2000 if same_page else 0)
            + max(0, 1000 - reverse_index * 20)
            + min(len(joined), 300)
        )
        candidates.append((score, reverse_index, trimmed))

    if not candidates:
        return []
    candidates.sort(key=lambda item: (item[0], -item[1]), reverse=True)
    return list(candidates[0][2])


# Compatibility name retained for any older internal call sites.
def _chromium_native_leaf_from_fragments(fragments):
    return _chromium_native_descendant_from_fragments(fragments)


def _chromium_native_descendant_has_semantic_role(values):
    """True when a native Chromium fragment describes a concrete browse leaf.

    A role-bearing fragment is safe to prefer over Chromium's unrelated DOM
    focus while NVDA is in browse mode.  Plain descriptive/help text is not:
    it may belong to the system-focused control and must not steal the browse
    caret presentation.
    """
    semantic_leaf_tokens = {
        "link", "button", "check box", "checkbox", "radio button",
        "edit", "combo box", "list item", "tree item", "tab",
        "menu item", "heading", "graphic", "switch", "spin button",
        "slider", "separator", "table", "row", "cell",
        "menu button", "toggle button",
    }
    try:
        norms = {
            " ".join(str(value or "").split()).strip().casefold()
            for value in (values or [])
            if str(value or "").strip()
        }
    except Exception:
        return False
    return bool(norms & semantic_leaf_tokens)


def _chromium_browse_mode_active(target_hwnd, obj=None):
    """Return True when NVDA's Chromium virtual buffer is in browse mode.

    This intentionally inspects only already-established NVDA objects and their
    treeInterceptor references.  It never walks Chromium .parent/.children
    properties, which previously caused watchdog stalls.
    """
    target_hwnd = int(target_hwnd or 0)
    candidates = []
    if obj is not None:
        candidates.append(obj)
    try:
        focus_obj = api.getFocusObject()
    except Exception:
        focus_obj = None
    if focus_obj is not None and focus_obj not in candidates:
        candidates.append(focus_obj)
    try:
        nav_obj = api.getNavigatorObject()
    except Exception:
        nav_obj = None
    if nav_obj is not None and nav_obj not in candidates:
        candidates.append(nav_obj)

    for candidate in candidates:
        try:
            if target_hwnd and int(_root_window_handle(candidate) or 0) != target_hwnd:
                continue
            interceptor = getattr(candidate, "treeInterceptor", None)
        except Exception:
            continue
        if not isinstance(interceptor, treeInterceptorHandler.DocumentTreeInterceptor):
            continue
        try:
            if not interceptor.passThrough:
                return True
        except Exception:
            continue
    return False


def _build_normalized_chromium_focus(fragments, target_hwnd, title_text, obj=None):
    current_context = _alt_tab_chromium_context_from_fragments(fragments)
    if current_context:
        context = _alt_tab_chromium_cache_context(
            target_hwnd, title_text, current_context
        )
    else:
        context = _alt_tab_chromium_cached_context(target_hwnd, title_text)

    if obj is None:
        obj = _native_focus_current_object(target_hwnd)
    parts = []
    seen = set()

    def add(value):
        value = " ".join(str(value or "").split()).strip()
        norm = value.casefold()
        if value and norm not in seen:
            seen.add(norm)
            parts.append(value)

    for value in context:
        add(value)

    # NVDA browse mode and Chromium system focus are independent.  A user can
    # leave the virtual caret on (for example) ``button, Stop answering`` while
    # Chromium keeps DOM/system focus on an unrelated control such as the
    # ``High`` menu button.  On reactivation NVDA often emits the correct browse
    # leaf *before* Chromium reasserts that DOM focus.  Preserve the browse leaf
    # whenever browse mode is active and the native fragment is a complete,
    # role-bearing leaf.  Generic containers retain the broader v59 rule, where
    # even a short separator/text descendant may be the only useful position.
    # Never replay a page-sized vbuf dump and never walk Chromium's tree.
    native_leaf = _chromium_native_descendant_from_fragments(fragments)
    generic_container = _chromium_role_is_generic_container(obj)
    browse_mode = _chromium_browse_mode_active(target_hwnd, obj=obj)
    native_leaf_is_semantic = _chromium_native_descendant_has_semantic_role(native_leaf)
    if native_leaf and (
        generic_container
        or (browse_mode and native_leaf_is_semantic)
    ):
        for value in native_leaf:
            add(value)
        if generic_container:
            reason = "generic container"
        else:
            reason = "browse caret over unrelated system focus"
        log.info(
            "Selected native Chromium browse descendant: target=%s role=%r "
            "browseMode=%s reason=%s descendant=%r",
            target_hwnd, getattr(obj, "role", None), browse_mode, reason, native_leaf,
        )
        return parts, _native_focus_object_key(obj, target_hwnd)

    name = ""
    description = ""
    try:
        name = getattr(obj, "name", "") or ""
    except Exception:
        pass
    try:
        description = getattr(obj, "description", "") or ""
    except Exception:
        pass
    role_label = _alt_tab_chromium_role_label(obj)

    # Generic Chromium containers are structural context, not useful leaves.
    # If no short native descendant was available above, keep only the context
    # rather than speaking the page title or an unnamed landmark as a leaf.
    if not _chromium_role_is_generic_container(obj):
        add(name)
        add(role_label)
        if _alt_tab_chromium_is_editable(obj):
            try:
                states = getattr(obj, "states", set()) or set()
                if getattr(controlTypes.State, "MULTILINE", None) in states:
                    add("multi line")
            except Exception:
                pass
            for value in _alt_tab_chromium_editable_extra_tokens(
                fragments, obj, context, role_label, description
            ):
                add(value)
        add(description)

    if parts:
        return parts, _native_focus_object_key(obj, target_hwnd)

    # Last-resort fallback: keep the richest already-generated native fragment.
    best = []
    for fragment in fragments:
        if len(" ".join(fragment or [])) > len(" ".join(best or [])):
            best = list(fragment or [])
    return best, _native_focus_object_key(obj, target_hwnd)


def _alt_tab_build_normalized_chromium_focus(state, target_hwnd):
    fragments = list((state or {}).get("chromium_focus_fragments") or [])
    return _build_normalized_chromium_focus(
        fragments, target_hwnd, (state or {}).get("title_text", "")
    )


def _alt_tab_deliver_normalized_chromium_focus(generation, token):
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if not state.get("alt_released"):
        return
    if int(state.get("chromium_focus_collect_token", 0) or 0) != int(token):
        return
    if state.get("chromium_normalized_delivered"):
        return
    try:
        target_hwnd = int(state.get("chromium_focus_target_hwnd", 0) or 0)
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        target_hwnd = foreground = 0
    if not target_hwnd or foreground != target_hwnd:
        return
    if _window_class_name(target_hwnd).casefold() != "chrome_widgetwin_1":
        return

    sequence, focus_key = _alt_tab_build_normalized_chromium_focus(state, target_hwnd)
    if not _plain_strings(sequence):
        return

    state["chromium_normalized_delivered"] = True
    state["chromium_normalized_focus_key"] = focus_key
    state["native_recent_focus_speech"] = []
    _alt_tab_note_native_focus_speech(state, generation, sequence)
    log.info(
        "Delivered normalized Chromium Alt+Tab focus: generation=%s target=%s "
        "focusKey=%r fragments=%r speech=%r",
        generation,
        target_hwnd,
        focus_key,
        list(state.get("chromium_focus_fragments") or []),
        _plain_strings(sequence),
    )
    _orig_speak(sequence)


def _alt_tab_capture_chromium_focus_fragment(state, generation, sequence, target_hwnd):
    """Debounce native Chromium focus fragments into one stable presentation."""
    target_hwnd = int(target_hwnd or 0)
    if not state or not target_hwnd:
        return False
    if _window_class_name(target_hwnd).casefold() != "chrome_widgetwin_1":
        return False

    frozen = _freeze_focus_speech_sequence(sequence)
    strings = [
        " ".join(value.split()).strip()
        for value in _plain_strings(frozen)
        if isinstance(value, str) and value.strip()
    ]
    if not strings:
        return True

    current_obj = _native_focus_current_object(target_hwnd)
    current_key = _native_focus_object_key(current_obj, target_hwnd)
    if state.get("chromium_normalized_delivered"):
        delivered_key = state.get("chromium_normalized_focus_key")
        if delivered_key is not None and current_key == delivered_key:
            log.info(
                "Suppressed late Chromium fragment after normalized Alt+Tab focus: "
                "generation=%s speech=%r",
                generation, strings,
            )
            return True
        # A genuinely different focus object appeared during the same protected
        # transition.  Start a fresh bounded collection for that object.
        state["chromium_normalized_delivered"] = False
        state["chromium_focus_fragments"] = []

    fragments = list(state.get("chromium_focus_fragments") or [])
    fragments.append(strings)
    state["chromium_focus_fragments"] = fragments[-16:]
    state["chromium_focus_target_hwnd"] = target_hwnd
    state["chromium_focus_collect_token"] = int(
        state.get("chromium_focus_collect_token", 0) or 0
    ) + 1
    token = int(state["chromium_focus_collect_token"])
    state["chromium_focus_last_at"] = time.monotonic()
    log.info(
        "Buffered Chromium Alt+Tab native focus fragment for normalization: "
        "generation=%s token=%s speech=%r",
        generation, token, strings,
    )
    core.callLater(
        ALT_TAB_CHROMIUM_NORMALIZE_SETTLE_MS,
        _alt_tab_deliver_normalized_chromium_focus,
        generation,
        token,
    )
    return True



def _alt_tab_explorer_is_items_view_context(sequence):
    strings = [" ".join(s.split()).strip().casefold() for s in _plain_strings(sequence)]
    if not strings:
        return False
    # Explorer's content container is normally exactly ``Items View, list``.
    # Accept the shorter first-pass form too, but never arbitrary list speech.
    if strings[0] != "items view":
        return False
    return len(strings) == 1 or any(s == "list" for s in strings[1:])


def _alt_tab_explorer_leaf_matches_current_focus(sequence, target_hwnd):
    obj = _native_focus_current_object(target_hwnd)
    if obj is None:
        return False
    try:
        if getattr(obj, "role", None) != LISTITEM_ROLE:
            return False
    except Exception:
        return False
    return _native_sequence_matches_focus_object(obj, sequence)


def _alt_tab_deliver_explorer_combined_focus(generation, token, context_timeout=False):
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return
    if int(state.get("explorer_focus_collect_token", 0) or 0) != int(token):
        return
    if state.get("explorer_focus_delivered"):
        return
    try:
        target = int(state.get("explorer_focus_target_hwnd", 0) or 0)
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        target = foreground = 0
    if not target or foreground != target or _window_class_name(target).casefold() != "cabinetwclass":
        return

    context = list(state.get("explorer_focus_context_sequence") or [])
    leaf = list(state.get("explorer_focus_leaf_sequence") or [])
    if not context:
        return
    if not leaf and not context_timeout:
        return

    if leaf:
        sequence = _focus_hierarchy_punctuate_context(context) + leaf
        reason = "context plus redirected item"
    else:
        sequence = context
        reason = "context hold expired without item"
    if not _plain_strings(sequence):
        return

    state["explorer_focus_delivered"] = True
    state["native_recent_focus_speech"] = []
    _alt_tab_note_native_focus_speech(state, generation, sequence)
    log.info(
        "Delivered combined Explorer Alt+Tab focus: generation=%s target=%s "
        "reason=%s context=%r leaf=%r speech=%r",
        generation,
        target,
        reason,
        _plain_strings(context),
        _plain_strings(leaf),
        _plain_strings(sequence),
    )
    _orig_speak(sequence)


def _alt_tab_capture_explorer_focus_fragment(state, generation, sequence, target_hwnd):
    """Combine Explorer's Items View context with its redirected focused item.

    Explorer's appModule intentionally moves focus from the dead CabinetWClass
    frame into Items View and then onto the selected DirectUI list item. Native
    NVDA therefore commonly emits ``Items View, list`` and the item name only a
    few milliseconds apart. The first utterance contains a CancellableSpeech
    command and can be invalidated by that redirect. Freeze the two native
    fragments and emit them once as one stable hierarchy instead.
    """
    target_hwnd = int(target_hwnd or 0)
    if not state or not target_hwnd:
        return False
    if _window_class_name(target_hwnd).casefold() != "cabinetwclass":
        return False

    frozen = _freeze_focus_speech_sequence(sequence)
    if not _plain_strings(frozen):
        return False

    context = list(state.get("explorer_focus_context_sequence") or [])
    if _alt_tab_explorer_is_items_view_context(frozen):
        state["explorer_focus_context_sequence"] = list(frozen)
        state["explorer_focus_leaf_sequence"] = []
        state["explorer_focus_target_hwnd"] = target_hwnd
        state["explorer_focus_delivered"] = False
        state["explorer_focus_collect_token"] = int(
            state.get("explorer_focus_collect_token", 0) or 0
        ) + 1
        token = int(state["explorer_focus_collect_token"])
        log.info(
            "Holding Explorer Items View Alt+Tab context for redirected item: "
            "generation=%s target=%s holdMs=%s speech=%r",
            generation,
            target_hwnd,
            ALT_TAB_EXPLORER_CONTEXT_HOLD_MS,
            _plain_strings(frozen),
        )
        core.callLater(
            ALT_TAB_EXPLORER_CONTEXT_HOLD_MS,
            _alt_tab_deliver_explorer_combined_focus,
            generation,
            token,
            True,
        )
        return True

    # Only intercept the subsequent native fragment when we are already holding
    # Items View and the fragment describes Explorer's *actual* focused list
    # item. Other Explorer speech remains native and untouched.
    if context and not state.get("explorer_focus_delivered"):
        if _alt_tab_explorer_leaf_matches_current_focus(frozen, target_hwnd):
            state["explorer_focus_leaf_sequence"] = list(frozen)
            state["explorer_focus_target_hwnd"] = target_hwnd
            state["explorer_focus_collect_token"] = int(
                state.get("explorer_focus_collect_token", 0) or 0
            ) + 1
            token = int(state["explorer_focus_collect_token"])
            log.info(
                "Captured Explorer redirected Alt+Tab item for combined focus: "
                "generation=%s target=%s speech=%r",
                generation,
                target_hwnd,
                _plain_strings(frozen),
            )
            # No extra settle after the leaf appears: the Explorer redirect has
            # already completed, so deliver on the next core turn.
            core.callLater(
                0,
                _alt_tab_deliver_explorer_combined_focus,
                generation,
                token,
            )
            return True
    return False


def _alt_tab_note_native_focus_speech(state, generation, sequence):
    state["native_focus_seen"] = True
    state["native_focus_serial"] = int(state.get("native_focus_serial", 0) or 0) + 1
    serial = int(state["native_focus_serial"])
    state["native_focus_idle_until"] = time.monotonic() + ALT_TAB_NATIVE_FOCUS_IDLE_MS / 1000.0
    log.info(
        "Passing native Alt+Tab focus speech unchanged: generation=%s serial=%s speech=%r",
        generation, serial, _plain_strings(sequence),
    )
    core.callLater(ALT_TAB_NATIVE_FOCUS_IDLE_MS, _alt_tab_native_focus_idle_finished, generation, serial)


def _alt_tab_focus_timeout(generation):
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if state.get("phase") == "focus_delivered":
        return
    if not state.get("alt_released"):
        return
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0
    log.info(
        "Alt+Tab focus capture hard timeout: generation=%s selectedTitle=%r "
        "foreground=%s foregroundTitle=%r elapsedAfterReleaseMs=%s",
        generation,
        state.get("title_text", ""),
        foreground,
        _window_text(foreground) if foreground else "",
        int(
            max(
                0.0,
                time.monotonic() - float(state.get("released_at", 0.0) or 0.0),
            )
            * 1000
        ),
    )
    _finish_alt_tab_transaction(generation, "focus capture timeout")


def _alt_tab_finish_focus_guard(generation):
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if state.get("phase") != "focus_delivered":
        return
    if time.monotonic() < float(state.get("focus_guard_until", 0.0) or 0.0):
        remaining = max(
            1,
            int((float(state.get("focus_guard_until", 0.0)) - time.monotonic()) * 1000),
        )
        core.callLater(remaining, _alt_tab_finish_focus_guard, generation)
        return
    _finish_alt_tab_transaction(generation, "focus speech guard elapsed")


def _alt_tab_try_deliver_focus(generation):
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    # Native NVDA owns Alt+Tab focus speech in v52. Older appModule/focus-cache
    # callbacks can still arrive during the transaction, but they are evidence
    # only and must never trigger a second synthetic hierarchy announcement.
    if state.get("native_focus_passthrough"):
        if not state.get("legacy_focus_delivery_suppressed_logged"):
            state["legacy_focus_delivery_suppressed_logged"] = True
            log.info(
                "Suppressed legacy Alt+Tab hierarchy delivery because native focus passthrough owns speech: "
                "generation=%s",
                generation,
            )
        return
    if not state.get("alt_released"):
        return
    if state.get("phase") == "focus_delivered":
        return
    if state.get("phase") != "released_wait_focus":
        return

    not_before = float(state.get("focus_not_before", 0.0) or 0.0)
    sequence = _focus_hierarchy_ready(
        state,
        not_before,
        _alt_tab_try_deliver_focus,
        generation,
    )
    if not sequence:
        return

    state["focus_sequence"] = list(sequence)
    state["phase"] = "focus_delivered"
    duration_ms = _estimate_alt_tab_speech_ms(sequence)
    state["focus_guard_until"] = (
        time.monotonic()
        + (duration_ms + ALT_TAB_FOCUS_POST_SAFETY_MS) / 1000.0
    )
    log.info(
        "Alt+Tab hierarchical focus spoken: generation=%s delayMode=%s durationMs=%s "
        "releaseToFocusMs=%s context=%r leaf=%r nativeTree=%r finalFocusLevels=%r speech=%r",
        generation,
        state.get("release_mode", ""),
        duration_ms,
        int(max(0.0, time.monotonic() - float(state.get("released_at", 0.0) or 0.0)) * 1000),
        _plain_strings(state.get("focus_context_sequence") or []),
        _plain_strings(state.get("focus_leaf_sequence") or []),
        _plain_strings(state.get("focus_native_tree_sequence") or []),
        _plain_strings(state.get("focus_full_descendant_tree_sequence") or []),
        _plain_strings(sequence),
    )

    # Submit focus as soon as it is valid, but never cancel an Alt+Tab title
    # which is already speaking.  NVDA's normal-priority speech manager queues
    # this sequence behind the in-progress title, so focus begins naturally at
    # the real title completion point with no synthetic 80 ms/title-duration gap.
    title_still_expected = bool(
        state.get("release_immediate_focus")
        and time.monotonic() < float(state.get("segment_end_at", 0.0) or 0.0)
    )
    if title_still_expected:
        log.info(
            "Queued Alt+Tab focus behind unfinished title without cancellation: "
            "generation=%s releaseToQueueMs=%s",
            generation,
            int(
                max(
                    0.0,
                    time.monotonic() - float(state.get("released_at", 0.0) or 0.0),
                )
                * 1000
            ),
        )
    _orig_speak(sequence)
    core.callLater(
        duration_ms + ALT_TAB_FOCUS_POST_SAFETY_MS,
        _alt_tab_finish_focus_guard,
        generation,
    )

def _alt_tab_title_finished(generation):
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if state.get("phase") != "title":
        return

    if not state.get("alt_released") and not _alt_key_is_down():
        _alt_tab_on_alt_release(generation)

    if state.get("alt_released"):
        state["phase"] = "released_wait_focus"
        state["release_mode"] = "during title"
        state["release_immediate_focus"] = True
        state["focus_not_before"] = float(state.get("released_at", 0.0) or time.monotonic())
        _alt_tab_arm_focus_timeout(generation)
        return

    # Position metadata is deliberately suppressed. The task-switcher chain is
    # linear for keyboard use, while Windows' row/column wording varies with the
    # current grid layout. Stay silent after the title until Alt is released.
    state["row_column_sequence"] = []
    state["phase"] = "waiting_release"
    log.info("Alt+Tab title completed; position metadata suppressed: generation=%s", generation)

def _alt_tab_row_column_finished(generation):
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if state.get("phase") != "row_column":
        return
    if not state.get("alt_released") and not _alt_key_is_down():
        _alt_tab_on_alt_release(generation)

    if state.get("alt_released"):
        state["phase"] = "released_wait_focus"
        state["release_mode"] = "during row/column"
        state["release_immediate_focus"] = True
        state["focus_not_before"] = float(state.get("released_at", 0.0) or time.monotonic())
        _alt_tab_arm_focus_timeout(generation)
        return
    state["phase"] = "waiting_release"
    log.info("Alt+Tab waiting silently for Alt release: generation=%s", generation)


def _alt_tab_is_switcher_hwnd(hwnd):
    try:
        return (winUser.getClassName(int(hwnd or 0)) or "").casefold() in ALT_TAB_SWITCHER_CLASSES
    except Exception:
        return False


def _alt_tab_probe_released_focus(generation, attempt=0):
    """Probe actual OS focus immediately after Alt is released.

    NVDA's queued gainFocus/speech events can trail the Windows foreground
    change by a few hundred milliseconds in Chromium.  This bounded probe asks
    Windows/NVDA's desktop focus source directly, but only after the foreground
    caption matches the task-switcher title.  It never walks an accessibility
    subtree and stops as soon as a real focused leaf is available.
    """
    if _foreground_application_owns_focus_speech():
        _yield_application_focus_speech()
        return False
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if not state.get("alt_released") or state.get("phase") != "released_wait_focus":
        return

    selected_title = _alt_tab_text_norm(state.get("title_text", ""))
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0

    identity_ready = _alt_tab_bind_target_identity(
        state, foreground, "Alt-release focus probe"
    )
    if identity_ready:
        _alt_tab_reconcile_bound_target_title(
            state, generation, "Alt-release focus probe"
        )
    target_ready = bool(
        identity_ready
        or (
            foreground
            and not _alt_tab_is_switcher_hwnd(foreground)
            and selected_title
            and _alt_tab_text_norm(_window_text(foreground)) == selected_title
        )
    )
    if target_ready:
        state["target_hwnd"] = foreground
        try:
            obj = _get_fresh_operating_system_focus()
        except Exception:
            obj = None
        try:
            belongs = bool(obj is not None and int(_root_window_handle(obj) or 0) == foreground)
        except Exception:
            belongs = False

        if belongs:
            try:
                prepared, sequence, obj_source = _build_focus_sequence_from_object(obj)
            except Exception:
                prepared, sequence, obj_source = False, [], "fresh OS focus"
            if prepared and sequence:
                if not state.get("focus_context_sequence"):
                    try:
                        context, context_source = _build_focus_container_sequence(obj, foreground)
                    except Exception:
                        context, context_source = [], ""
                    if context:
                        _focus_hierarchy_consider(
                            state,
                            context,
                            source="Alt-release OS context: %s" % context_source,
                        )
                _focus_hierarchy_consider(
                    state,
                    sequence,
                    source="Alt-release fresh OS focus: %s" % obj_source,
                    obj=obj,
                )
                if _focus_hierarchy_object_is_leaf(obj):
                    log.info(
                        "Alt-release fresh OS focus acquired: generation=%s attempt=%s "
                        "releaseToProbeMs=%s target=%s focus=%s speech=%r",
                        generation,
                        attempt,
                        int(max(0.0, time.monotonic() - float(state.get("released_at", 0.0) or 0.0)) * 1000),
                        foreground,
                        _focus_object_summary(obj),
                        _plain_strings(sequence),
                    )
                    _focus_hierarchy_use_matching_cached_window_tree(
                        state,
                        generation,
                        "Alt-release fresh OS focus",
                    )
                    _alt_tab_try_deliver_focus(generation)
                    return

    if attempt + 1 < ALT_TAB_RELEASE_FOCUS_PROBE_MAX_ATTEMPTS:
        core.callLater(
            ALT_TAB_RELEASE_FOCUS_PROBE_MS,
            _alt_tab_probe_released_focus,
            generation,
            attempt + 1,
        )


def _alt_tab_buffer_pre_release_target_focus(state, generation, sequence, foreground):
    """Keep the best real target focus utterance that arrives while Alt is held.

    Some providers, especially Chromium/UIA, settle keyboard focus before the
    user releases Alt.  The old transaction discarded that speech as if it were
    task-switcher row/column metadata, leaving nothing to announce on release.
    """
    if not state or state.get("alt_released"):
        return False
    foreground = int(foreground or 0)
    if not foreground or _alt_tab_is_switcher_hwnd(foreground):
        return False
    selected_title = _alt_tab_text_norm(state.get("title_text", ""))
    foreground_title = _alt_tab_text_norm(_window_text(foreground))
    if not selected_title or foreground_title != selected_title:
        return False

    candidate, _stripped_title, _stripped_window = _alt_tab_strip_selected_title_prefix(
        sequence, state
    )
    frozen = _freeze_focus_speech_sequence(candidate)
    if not _plain_strings(frozen):
        return False

    score = _native_focus_sequence_score(
        frozen, state.get("title_text", ""), focus_context=False
    )
    if score <= 1:
        return False

    previous_score = int(state.get("pre_release_focus_score", -1) or -1)
    # Prefer richer focus wording; for equal-quality native presentations keep
    # the newest one because it is closest to the settled focus at Alt release.
    if score < previous_score:
        return True

    state["pre_release_focus_sequence"] = list(frozen)
    state["pre_release_focus_score"] = score
    state["pre_release_focus_at"] = time.monotonic()
    state["pre_release_focus_target_hwnd"] = foreground
    state["pre_release_focus_token"] = int(
        state.get("pre_release_focus_token", 0) or 0
    ) + 1
    log.info(
        "Buffered pre-release Alt+Tab target focus: generation=%s target=%s "
        "score=%s speech=%r",
        generation,
        foreground,
        score,
        _plain_strings(frozen),
    )
    return True


def _alt_tab_deliver_buffered_pre_release_focus(generation, token):
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if not state.get("alt_released") or state.get("native_focus_seen"):
        return
    if int(state.get("pre_release_focus_token", 0) or 0) != int(token):
        return

    sequence = list(state.get("pre_release_focus_sequence") or [])
    if not _plain_strings(sequence):
        return

    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0
    selected_title = _alt_tab_text_norm(state.get("title_text", ""))
    foreground_title = _alt_tab_text_norm(_window_text(foreground)) if foreground else ""
    identity_matches = _alt_tab_target_identity_matches(state, foreground)
    if (
        not foreground
        or _alt_tab_is_switcher_hwnd(foreground)
        or (
            not identity_matches
            and (not selected_title or foreground_title != selected_title)
        )
    ):
        log.info(
            "Discarded buffered pre-release Alt+Tab focus because target changed: "
            "generation=%s foreground=%s foregroundTitle=%r selectedTitle=%r",
            generation, foreground, foreground_title, selected_title,
        )
        return

    if _alt_tab_bind_target_identity(
        state, foreground, "buffered pre-release focus"
    ):
        _alt_tab_reconcile_bound_target_title(
            state, generation, "buffered pre-release focus"
        )
    # Provider-owned focus must not be preceded by this older buffered wrapper.
    if _focus_policy_call("suppress_scaffolding", state, sequence, default=False):
        state["suppressed_speech"] = state.get("suppressed_speech", 0) + 1
        return
    if state.get("appmodule_focus_normalizer_active"):
        return
    # Chromium uses the same normalizer for pre-release fallback speech as for
    # ordinary post-release native fragments.  This prevents a slow first load
    # from bypassing the first-visit/revisit normalization just because its best
    # focus utterance happened to arrive while Alt was still held.
    if _window_class_name(foreground).casefold() == "chrome_widgetwin_1":
        _alt_tab_capture_chromium_focus_fragment(
            state, generation, sequence, foreground
        )
        log.info(
            "Routed buffered pre-release Chromium focus through normalizer: "
            "generation=%s target=%s score=%s speech=%r",
            generation,
            foreground,
            state.get("pre_release_focus_score", -1),
            _plain_strings(sequence),
        )
        return

    # The utterance was suppressed while Alt was held, so it is not a duplicate
    # even though it originated from NVDA's native focus pipeline.
    _alt_tab_note_native_focus_speech(state, generation, sequence)
    log.info(
        "Delivered buffered pre-release Alt+Tab focus after release: "
        "generation=%s target=%s score=%s speech=%r",
        generation,
        foreground,
        state.get("pre_release_focus_score", -1),
        _plain_strings(sequence),
    )
    _orig_speak(sequence)


def _alt_tab_schedule_pre_release_focus_fallback(state, generation):
    sequence = list((state or {}).get("pre_release_focus_sequence") or [])
    if not _plain_strings(sequence):
        return
    token = int(state.get("pre_release_focus_token", 0) or 0)
    core.callLater(
        ALT_TAB_PRE_RELEASE_FOCUS_FALLBACK_MS,
        _alt_tab_deliver_buffered_pre_release_focus,
        generation,
        token,
    )



def _alt_tab_windows_with_exact_title(title_text):
    """Return visible top-level HWNDs whose caption exactly matches title_text.

    This is a Win32-only lookup used to relate a task-switcher label to an
    owned modal/dialog foreground.  It does not touch the accessibility tree.
    """
    wanted = _alt_tab_text_norm(title_text)
    if not wanted:
        return []
    result = []
    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    @WNDENUMPROC
    def enum_proc(hwnd, _lparam):
        try:
            hwnd = int(hwnd or 0)
            if not hwnd or _alt_tab_is_switcher_hwnd(hwnd):
                return True
            if not user32.IsWindowVisible(hwnd):
                return True
            if _alt_tab_text_norm(_window_text(hwnd)) == wanted:
                result.append(hwnd)
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(enum_proc, 0)
    except Exception:
        log.debugWarning(
            "Unable to enumerate windows for Alt+Tab owned-dialog validation",
            exc_info=True,
        )
    return result


def _alt_tab_native_owner_chain_contains(hwnd, candidate_hwnd):
    """True when candidate_hwnd occurs in hwnd's native GW_OWNER chain."""
    hwnd = int(hwnd or 0)
    candidate_hwnd = int(candidate_hwnd or 0)
    if not hwnd or not candidate_hwnd:
        return False
    user32 = ctypes.windll.user32
    GW_OWNER = 4
    seen = set()
    current = hwnd
    for _ in range(16):
        if not current or current in seen:
            break
        seen.add(current)
        try:
            current = int(user32.GetWindow(current, GW_OWNER) or 0)
        except Exception:
            return False
        if current == candidate_hwnd:
            return True
    return False


def _alt_tab_try_rebind_owned_dialog(state, generation, foreground, *, source):
    """Accept an owned/same-app dialog activated for the selected Alt+Tab task.

    Windows' task switcher can label a task with its owner/main top-level window
    while activation correctly restores a modal child dialog.  In that case the
    foreground title differs from the selected task title even though the dialog
    is the real target.  Validate the relationship using native HWND/PID/owner
    information, then bind focus delivery to the actual dialog HWND while
    retaining the task-switcher title for duplicate-prefix handling.

    The same-process fallback is intentionally narrow: the actual foreground
    must be dialog-like and the selected title must resolve to visible windows
    in exactly one process.  This covers wx/#32770 dialogs that do not expose a
    useful GW_OWNER link without allowing arbitrary same-process windows.
    """
    if state is None or not state.get("alt_released"):
        return False
    try:
        foreground = int(foreground or 0)
    except Exception:
        foreground = 0
    if not foreground or _alt_tab_is_switcher_hwnd(foreground):
        return False
    if not _window_is_dialog_like(foreground):
        return False

    selected_title_text = (state.get("title_text") or "").strip()
    selected_title = _alt_tab_text_norm(selected_title_text)
    foreground_title_text = (_window_text(foreground) or "").strip()
    foreground_title = _alt_tab_text_norm(foreground_title_text)
    if not selected_title or not foreground_title or foreground_title == selected_title:
        return False

    foreground_pid = int(_window_process_id(foreground) or 0)
    if not foreground_pid:
        return False

    selected_hwnds = _alt_tab_windows_with_exact_title(selected_title_text)
    if not selected_hwnds:
        return False

    owner_match = False
    owner_match_hwnd = 0
    same_pid_matches = []
    for hwnd in selected_hwnds:
        try:
            pid = int(_window_process_id(hwnd) or 0)
        except Exception:
            pid = 0
        if pid and pid == foreground_pid:
            same_pid_matches.append(hwnd)

        # Window ownership is an HWND relationship, not a process relationship.
        # Chromium/Edge can create a native common Open/Save dialog in a
        # different msedge.exe process from the Chrome_WidgetWin_1 selected in
        # the task switcher.  Requiring equal PIDs before walking GW_OWNER made
        # us reject exactly that legitimate modal return: Windows foreground and
        # NVDA focus were already on the dialog, but its speech was classified as
        # non-target because ``Open`` did not equal the cached ``ChatGPT`` title.
        # Check the native owner chain for every exact-title candidate first; a
        # cross-process owner match is stronger evidence than a caption/PID
        # heuristic and remains safe when several browser processes are alive.
        if _alt_tab_native_owner_chain_contains(foreground, hwnd):
            owner_match = True
            owner_match_hwnd = hwnd

    # Some wx dialogs are independent top-level #32770 windows even though
    # Windows groups/restores them with the owning application task.  Permit
    # that shape only when the selected title resolves to one process and that
    # process is the dialog's process.
    selected_pids = {
        int(_window_process_id(hwnd) or 0)
        for hwnd in selected_hwnds
        if int(_window_process_id(hwnd) or 0)
    }
    same_process_dialog = bool(
        same_pid_matches
        and len(selected_pids) == 1
        and foreground_pid in selected_pids
    )
    if not owner_match and not same_process_dialog:
        return False

    previous_target = int(state.get("target_hwnd", 0) or 0)
    state["target_hwnd"] = foreground
    state["target_pid"] = foreground_pid
    state["target_identity_source"] = source
    state["resolved_foreground_title"] = foreground_title_text
    state["owned_dialog_rebound"] = True
    state["owned_dialog_parent_title"] = selected_title_text
    state["owned_dialog_parent_hwnds"] = list(same_pid_matches)
    state["owned_dialog_rebind_source"] = source

    log.info(
        "Rebound Alt+Tab selected task to restored owned dialog: "
        "generation=%s source=%s previousTarget=%s target=%s "
        "selectedTitle=%r dialogTitle=%r pid=%s ownerMatch=%s ownerHwnd=%s "
        "samePidParentHwnds=%r",
        generation,
        source,
        previous_target,
        foreground,
        selected_title_text,
        foreground_title_text,
        foreground_pid,
        owner_match,
        owner_match_hwnd,
        same_pid_matches,
    )
    return True


def _alt_tab_bind_released_foreground_title(
    state,
    generation,
    foreground,
    *,
    source,
    speak_title=True,
):
    """Bind a fast-release Alt+Tab transaction to the real foreground window.

    If Alt is released before task-switcher title speech arrives, the first
    subsequent native utterance can be application focus content (for Explorer,
    commonly ``Items View, list``).  Never reinterpret that focus content as
    the selected window title.  Once Windows has exposed a real non-switcher
    foreground distinct from the source window, its HWND caption is the
    authoritative selected title.
    """
    if state is None or not state.get("alt_released"):
        return False
    if state.get("phase") != "await_initial":
        return False
    try:
        foreground = int(foreground or 0)
    except Exception:
        foreground = 0
    if not foreground or _alt_tab_is_switcher_hwnd(foreground):
        return False

    source_hwnd = int(state.get("source_hwnd", 0) or 0)
    if source_hwnd and foreground == source_hwnd:
        # The OS has not completed the switch yet.  Keep waiting rather than
        # binding the transaction to the window we are leaving.
        return False

    title_text = (_policy_dialog_owner_title(foreground) or _window_text(foreground) or "").strip()
    if not _alt_tab_title_text_is_plausible(title_text):
        return False

    state["title_text"] = title_text
    state["title_sequence"] = [title_text]
    state["row_column_sequence"] = []
    _alt_tab_bind_target_identity(state, foreground, source)
    state["phase"] = "released_wait_focus"
    state["release_mode"] = "before initial title; bound from foreground"
    state["release_immediate_focus"] = True
    state["focus_not_before"] = float(
        state.get("released_at", 0.0) or time.monotonic()
    )

    log.info(
        "Bound fast-release Alt+Tab title from real foreground: "
        "generation=%s source=%s sourceHwnd=%s target=%s title=%r",
        generation,
        source,
        source_hwnd,
        foreground,
        title_text,
    )
    if speak_title:
        _orig_speak([title_text])
        log.info(
            "Alt+Tab title spoken from real foreground after fast release: "
            "generation=%s title=%r",
            generation,
            title_text,
        )

    _alt_tab_arm_focus_timeout(generation)
    _alt_tab_schedule_pre_release_focus_fallback(state, generation)
    return True


def _alt_tab_on_alt_release(generation):
    if _foreground_application_owns_focus_speech():
        _yield_application_focus_speech()
        return False
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if state.get("alt_released"):
        return

    state["alt_released"] = True
    state["released_at"] = time.monotonic()
    phase = state.get("phase")
    log.info("Alt released: generation=%s phase=%s", generation, phase)

    if phase == "focus_delivered":
        return

    if phase == "waiting_release":
        state["release_mode"] = "after title"
    elif phase == "await_initial":
        # Very fast release: if Windows has already switched to a different
        # real foreground, bind the selected title from that HWND *before* any
        # focus utterance can be mistaken for a title (e.g. Explorer's
        # ``Items View, list``). If the OS still reports the source/switcher,
        # keep waiting; gainFocus/the speech hook will bind as soon as the real
        # target appears.
        try:
            foreground = int(winUser.getForegroundWindow() or 0)
        except Exception:
            foreground = 0
        if _alt_tab_bind_released_foreground_title(
            state, generation, foreground, source="alt release"
        ):
            return
        state["release_mode"] = "before initial title"
        state["release_immediate_focus"] = True
        _alt_tab_arm_focus_timeout(generation)
        return
    elif phase == "title":
        state["release_mode"] = "during title"
    elif phase == "row_column":
        state["release_mode"] = "during row/column"
    else:
        state["release_mode"] = str(phase or "release")

    # Alt release is the only timing gate for focus. Do not wait for the
    # title's estimated end and do not add ALT_TAB_FOCUS_GAP_MS. If the title is
    # still speaking, focus is submitted immediately at normal priority and
    # therefore queues behind that title rather than cancelling it.
    state["release_immediate_focus"] = True
    state["phase"] = "released_wait_focus"
    state["focus_not_before"] = state["released_at"]

    # After release, the real non-switcher foreground HWND is authoritative.
    # The task-switcher caption may be stale when an application changes its
    # title in place (for example, when an application changes the active terminal tab).
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0
    if foreground and not _alt_tab_is_switcher_hwnd(foreground):
        if _alt_tab_bind_target_identity(state, foreground, "Alt release"):
            _alt_tab_reconcile_bound_target_title(
                state, generation, "Alt release"
            )

    # Native NVDA owns the release-time focus announcement. Keep this
    # transaction alive to remove exact repeats of the already-spoken selected
    # title (including ``<title>, window`` and the title prefix of
    # ``<title>, document``) and to protect the task-switcher title from native
    # cancellation. Remaining native focus speech is passed through intact.
    _alt_tab_arm_focus_timeout(generation)
    _alt_tab_schedule_pre_release_focus_fallback(state, generation)



def _alt_tab_poll_alt(generation):
    state = _alt_tab_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if state.get("alt_released"):
        return
    if _alt_key_is_down():
        core.callLater(ALT_TAB_POLL_MS, _alt_tab_poll_alt, generation)
        return
    _alt_tab_on_alt_release(generation)


def _start_alt_tab_transaction(gesture):
    """Start or supersede exactly one deterministic Alt+Tab selection."""
    global _alt_tab_generation, _alt_tab_state

    old = _alt_tab_state
    if old is not None:
        old_generation = int(old.get("generation", 0))
        _release_focus_transition_vbuf_guard(old, "superseded by another Tab")
        _alt_tab_state = None
        log.info(
            "Alt+Tab transaction superseded by another Tab: oldGeneration=%s phase=%s",
            old_generation,
            old.get("phase"),
        )

    # A repeated Tab explicitly selects a different window, so cancelling the
    # previous selection is intentional. This bypasses our cancellation hook;
    # Alt *release* never comes through this path.
    try:
        if _orig_cancel_speech is not None:
            _orig_cancel_speech()
    except Exception:
        log.debugWarning("Unable to cancel superseded Alt+Tab speech", exc_info=True)

    _alt_tab_generation += 1
    generation = _alt_tab_generation
    try:
        source_hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        source_hwnd = 0
    if _alt_tab_is_switcher_hwnd(source_hwnd):
        source_hwnd = 0

    _alt_tab_state = {
        "generation": generation,
        "phase": "await_initial",
        "started_at": time.monotonic(),
        "alt_released": False,
        "title_text": "",
        "task_switcher_title_text": "",
        "title_reconciled_to_target": False,
        "title_sequence": [],
        "row_column_sequence": [],
        "focus_sequence": [],
        "focus_context_sequence": [],
        "focus_context_at": 0.0,
        "focus_leaf_sequence": [],
        "focus_leaf_score": -100000,
        "focus_leaf_at": 0.0,
        "focus_leaf_source": "",
        "focus_weak_sequence": [],
        "focus_weak_at": 0.0,
        "focus_native_tree_sequence": [],
        "focus_native_tree_at": 0.0,
        "focus_native_tree_source": "",
        "focus_native_tree_has_leaf": False,
        "focus_full_descendant_tree_sequence": [],
        "focus_full_descendant_tree_at": 0.0,
        "focus_full_descendant_tree_source": "",
        "focus_full_descendant_tree_final": False,
        "focus_not_before": 0.0,
        "focus_guard_until": 0.0,
        "focus_timeout_armed": False,
        "descendant_restore_pending": False,
        "descendant_restore_done": False,
        "descendant_restore_attempts": 0,
        "target_hwnd": 0,
        "target_pid": 0,
        "target_identity_source": "",
        "source_hwnd": source_hwnd,
        "pre_release_live_target_hwnd": 0,
        "pre_release_live_target_pid": 0,
        "resolved_foreground_title": "",
        "owned_dialog_rebound": False,
        "owned_dialog_parent_title": "",
        "owned_dialog_parent_hwnds": [],
        "owned_dialog_rebind_source": "",
        "release_mode": "",
        "release_immediate_focus": False,
        "native_title_window_stripped": False,
        "native_title_prefix_strip_count": 0,
        "native_focus_passthrough": True,
        "legacy_focus_delivery_suppressed_logged": False,
        "native_focus_seen": False,
        "native_focus_serial": 0,
        "native_focus_idle_until": 0.0,
        "native_recent_focus_speech": [],
        "native_focus_event_serial": 0,
        "native_focus_object_key": None,
        "native_focus_event_at": 0.0,
        "switcher_title_hint": "",
        "pre_release_focus_sequence": [],
        "pre_release_focus_score": -1,
        "pre_release_focus_at": 0.0,
        "pre_release_focus_target_hwnd": 0,
        "pre_release_focus_token": 0,
        "chromium_focus_fragments": [],
        "chromium_focus_target_hwnd": 0,
        "chromium_focus_collect_token": 0,
        "chromium_focus_last_at": 0.0,
        "chromium_normalized_delivered": False,
        "chromium_normalized_focus_key": None,
        "explorer_focus_context_sequence": [],
        "explorer_focus_leaf_sequence": [],
        "explorer_focus_target_hwnd": 0,
        "explorer_focus_collect_token": 0,
        "explorer_focus_delivered": False,
        "native_structural_focus_pending": False,
        "native_structural_focus_obj": None,
        "native_structural_focus_started_at": 0.0,
        "native_structural_held_speech": None,
        "native_structural_hold_token": 0,
        "appmodule_focus_candidate_token": 0,
        "appmodule_focus_candidate_object_key": None,
        "appmodule_focus_candidate_delivered": False,
        "suppressed_speech": 0,
        "suppressed_cancel": 0,
        "reverse": "shift" in _normalized_gesture_keys(gesture),
        "vbuf_guard_token": None,
    }
    _alt_tab_state["vbuf_guard_token"] = _arm_focus_transition_vbuf_guard(
        "alt-tab",
        generation,
    )
    log.info(
        "Alt+Tab transaction armed: generation=%s reverse=%s",
        generation,
        _alt_tab_state["reverse"],
    )
    core.callLater(ALT_TAB_POLL_MS, _alt_tab_poll_alt, generation)


def _abort_alt_tab_for_user_input(reason):
    state = _alt_tab_state
    if state is None:
        return
    generation = int(state.get("generation", 0))
    _finish_alt_tab_transaction(generation, "user input: " + reason)


def _handle_alt_tab_speech(sequence, args, kwargs):
    """Capture native task-switcher/release speech and deliver each phase once."""
    state = _alt_tab_state
    if state is None:
        return False, None

    # Never consume private MiniTray controller commands as Alt+Tab content.
    first = _first_string(sequence)
    if isinstance(first, str) and first.startswith("\x01MT"):
        return False, None

    generation = int(state.get("generation", 0))
    phase = state.get("phase")

    if phase == "focus_delivered":
        if time.monotonic() < float(state.get("focus_guard_until", 0.0) or 0.0):
            state["suppressed_speech"] += 1
            log.info(
                "Suppressed late native speech during Alt+Tab focus guard: "
                "generation=%s speech=%r",
                generation,
                _plain_strings(sequence),
            )
            return True, None
        _finish_alt_tab_transaction(generation, "focus guard elapsed before late speech")
        return False, None

    if phase == "await_initial" and state.get("alt_released"):
        try:
            released_foreground = int(winUser.getForegroundWindow() or 0)
        except Exception:
            released_foreground = 0
        if _alt_tab_bind_released_foreground_title(
            state,
            generation,
            released_foreground,
            source="post-release speech",
        ):
            # The current sequence is focus content from the now-bound target.
            # Continue through the normal post-release focus path below rather
            # than parsing its first string as a task-switcher title.
            phase = state.get("phase")

    if phase == "await_initial":
        title_sequence, row_column, title_text = _alt_tab_split_initial_sequence(sequence)
        title_source = ""
        rejected_uncorroborated_title = False
        if title_sequence:
            title_source = _alt_tab_initial_title_corroboration_source(
                title_text,
                state,
            )
            if not title_source:
                rejected_uncorroborated_title = True
                state["suppressed_speech"] += 1
                try:
                    diagnostic_foreground = int(winUser.getForegroundWindow() or 0)
                except Exception:
                    diagnostic_foreground = 0
                log.info(
                    "Rejected uncorroborated speech as Alt+Tab title: "
                    "generation=%s sourceHwnd=%s foreground=%s "
                    "switcherHint=%r candidate=%r speech=%r",
                    generation,
                    int(state.get("source_hwnd", 0) or 0),
                    diagnostic_foreground,
                    state.get("switcher_title_hint", ""),
                    title_text,
                    _plain_strings(sequence),
                )
                title_sequence, row_column, title_text = [], [], ""
        if not title_sequence:
            hint = (state.get("switcher_title_hint") or "").strip()
            if _alt_tab_title_text_is_plausible(hint):
                title_sequence, row_column, title_text = [hint], [], hint
                title_source = "task-switcher focus hint recovery"
                log.info(
                    "Recovered Alt+Tab selected title from task-switcher focus object: "
                    "generation=%s rejectedSpeech=%r title=%r",
                    generation, _plain_strings(sequence), hint,
                )
            else:
                if not rejected_uncorroborated_title:
                    state["suppressed_speech"] += 1
                log.info(
                    "Suppressed pre-title Alt+Tab chatter: generation=%s speech=%r",
                    generation,
                    _plain_strings(sequence),
                )
                return True, None

        live_title = _alt_tab_live_foreground_title_override(state, title_text)
        if live_title:
            title_text = live_title
            title_sequence = [live_title]
            title_source = "live foreground HWND/PID override"

        state["title_sequence"] = title_sequence
        state["title_text"] = title_text
        state["row_column_sequence"] = []
        state["phase"] = "title"
        duration_ms = _estimate_alt_tab_transition_ms(title_sequence)
        state["segment_end_at"] = time.monotonic() + duration_ms / 1000.0
        state["suppressed_speech"] += 1
        log.info(
            "Alt+Tab title spoken: generation=%s transitionMs=%s altReleased=%s "
            "title=%r corroboratedBy=%s suppressedPosition=%r",
            generation,
            duration_ms,
            state.get("alt_released"),
            title_text,
            title_source,
            _plain_strings(row_column),
        )
        _orig_speak(title_sequence)
        if state.get("alt_released"):
            # Fast release: keep the title and do not make focus wait for its
            # estimate or the historical 80 ms gap. A ready focus sequence is
            # submitted immediately and queues behind the unfinished title.
            state["phase"] = "released_wait_focus"
            state["release_immediate_focus"] = True
            state["focus_not_before"] = float(
                state.get("released_at", 0.0) or time.monotonic()
            )
            try:
                foreground = int(winUser.getForegroundWindow() or 0)
            except Exception:
                foreground = 0
            if foreground and not _alt_tab_is_switcher_hwnd(foreground):
                _alt_tab_bind_target_identity(
                    state, foreground, "post-release task-switcher title"
                )
            _alt_tab_arm_focus_timeout(generation)
            _alt_tab_schedule_pre_release_focus_fallback(state, generation)
        else:
            core.callLater(duration_ms, _alt_tab_title_finished, generation)
        return True, None

    # While Alt is held, the task switcher may already have transferred real
    # focus to the target application.  Buffer useful target-window focus speech
    # instead of throwing it away.  Actual switcher row/column chatter remains
    # suppressed exactly as before.
    if not state.get("alt_released"):
        try:
            held_foreground = int(winUser.getForegroundWindow() or 0)
        except Exception:
            held_foreground = 0
        if _alt_tab_buffer_pre_release_target_focus(
            state, generation, sequence, held_foreground
        ):
            state["suppressed_speech"] += 1
            return True, None

        position = _alt_tab_extract_held_position_sequence(sequence, state)
        if position:
            log.info(
                "Suppressed Alt+Tab native position metadata: generation=%s phase=%s speech=%r",
                generation,
                phase,
                _plain_strings(position),
            )
        state["suppressed_speech"] += 1
        return True, None

    # After release, NVDA's own focus announcement is authoritative. The task
    # switcher title has already been spoken, so strip only an exact leading
    # replay of that selected title from every post-release sequence. If the
    # replay is ``<title>, window``, strip the attached window role as well; for
    # ``<title>, document`` keep ``document``. Everything else is passed through
    # unchanged. No hierarchy reconstruction or parent/leaf normalization occurs.
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0
    if foreground and not _alt_tab_is_switcher_hwnd(foreground):
        if _alt_tab_bind_target_identity(state, foreground, "post-release speech"):
            _alt_tab_reconcile_bound_target_title(
                state, generation, "post-release speech"
            )
    selected_title = _alt_tab_text_norm(state.get("title_text", ""))
    foreground_title = _alt_tab_text_norm(_window_text(foreground)) if foreground else ""
    bound_target = int(state.get("target_hwnd", 0) or 0)
    target_matches_foreground = _alt_tab_target_identity_matches(state, foreground)

    # A task-switcher item can represent an application/window whose active
    # modal child has a different caption.  If Windows restores that dialog,
    # validate its native owner/process relationship and bind the transaction
    # to the real foreground HWND instead of rejecting its focus speech merely
    # because the captions differ.
    if (
        foreground
        and not _alt_tab_is_switcher_hwnd(foreground)
        and selected_title
        and foreground_title != selected_title
        and not target_matches_foreground
    ):
        if _alt_tab_try_rebind_owned_dialog(
            state,
            generation,
            foreground,
            source="post-release speech",
        ):
            bound_target = int(state.get("target_hwnd", 0) or 0)
            target_matches_foreground = _alt_tab_target_identity_matches(
                state, foreground
            )

    if (
        not foreground
        or _alt_tab_is_switcher_hwnd(foreground)
        or (
            selected_title
            and foreground_title != selected_title
            and not target_matches_foreground
        )
    ):
        state["suppressed_speech"] += 1
        log.info(
            "Suppressed non-target native speech while awaiting Alt+Tab focus: "
            "generation=%s foreground=%s foregroundTitle=%r selectedTitle=%r "
            "boundTarget=%s speech=%r",
            generation,
            foreground,
            foreground_title,
            selected_title,
            int(state.get("target_hwnd", 0) or 0),
            _plain_strings(sequence),
        )
        return True, None

    state["target_hwnd"] = foreground
    native_sequence, stripped_title, stripped_window = _alt_tab_strip_selected_title_prefix(
        sequence, state
    )
    if stripped_title:
        state["suppressed_speech"] += 1
        log.info(
            "Stripped repeated selected Alt+Tab title prefix: generation=%s "
            "removedWindow=%s original=%r remainder=%r",
            generation, stripped_window, _plain_strings(sequence),
            _plain_strings(native_sequence),
        )
        if not _plain_strings(native_sequence):
            return True, None

    # Suppress known provider scaffolding even before the first delayed
    # authoritative candidate arrives. This hook never runs on ordinary keys.
    scaffolding = _focus_policy_call("suppress_scaffolding", state, native_sequence, default=False)
    if scaffolding:
        state["suppressed_speech"] += 1
        return True, None

    if state.get("appmodule_focus_normalizer_active"):
        state["suppressed_speech"] += 1
        log.info(
            "Suppressed raw Alt+Tab focus while appModule normalization owns target: "
            "generation=%s target=%s speech=%r",
            generation, foreground, _plain_strings(native_sequence),
        )
        return True, None

    # Chromium's first activation after a virtual-buffer rebuild and a later
    # revisit can expose different amounts of native document/landmark context.
    # This fallback is retained for Chromium applications without an appModule
    # focus normalizer; Edge now resolves its provider-specific candidate locally.
    # Collect those already-generated native fragments for a tiny bounded settle
    # period, then emit one stable presentation based on the current focused
    # object plus native context learned for this exact window/title.  No parent
    # traversal and no getObjectSpeech() probing is performed.
    if _alt_tab_capture_chromium_focus_fragment(
        state, generation, native_sequence, foreground
    ):
        state["suppressed_speech"] += 1
        return True, None

    # Explorer's dead-frame redirect commonly emits Items View and then the
    # selected DirectUI list item only a few milliseconds later. Combine those
    # two native fragments so the cancellable context cannot disappear before
    # the item is spoken.
    if _alt_tab_capture_explorer_focus_fragment(
        state, generation, native_sequence, foreground
    ):
        state["suppressed_speech"] += 1
        return True, None

    # Non-Chromium providers can still briefly report a broad structural focus.
    # Keep the existing native structural settle behavior for them.
    if _alt_tab_maybe_hold_structural_speech(
        state, generation, native_sequence, args, kwargs
    ):
        return True, None

    if _alt_tab_or_minitray_filter_repeated_terminal_prompt(
        state, native_sequence, foreground, "alt-tab"
    ):
        state["suppressed_speech"] += 1
        return True, None

    # Any application can occasionally re-present the same focused object while
    # a native focus transition settles. Keep the first native presentation and
    # drop only a tiny-window equivalent repeat for the same focus identity.
    # Chromium retains a narrow compatibility fallback for its pre/post-gainFocus
    # ordering quirk.
    if _native_focus_should_suppress_immediate_repeat(
        state, native_sequence, foreground, "alt-tab"
    ):
        state["suppressed_speech"] += 1
        return True, None

    # Bypass the rest of this plugin's focus classifiers so the settled native
    # NVDA focus announcement remains byte/order-identical after the one
    # title/window prefix removal above.
    _alt_tab_note_native_focus_speech(state, generation, native_sequence)
    _orig_speak(native_sequence, *args, **kwargs)
    return True, None



def _window_focus_title_norm(text):
    return " ".join((text or "").split()).strip().casefold()


def _window_focus_title_is_transient_executable_path(text):
    """True for a full executable path used as a transient window caption."""
    candidate = (text or "").strip().strip('"').replace("/", "\\")
    return bool(re.match(
        r"^[A-Za-z]:\\.+\.exe$",
        candidate,
        flags=re.IGNORECASE,
    ))


def _window_focus_target_is_eligible(hwnd):
    hwnd = int(hwnd or 0)
    if not hwnd or _alt_tab_is_switcher_hwnd(hwnd):
        return False
    if _window_class_name(hwnd) in WINDOW_FOCUS_EXCLUDED_CLASSES:
        return False
    return bool((_window_text(hwnd) or "").strip())


def _window_focus_finish(generation, reason):
    global _window_focus_state
    state = _window_focus_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    _release_focus_transition_vbuf_guard(state, reason)
    log.info(
        "Window focus transaction ended: generation=%s reason=%s phase=%s target=%s "
        "title=%r suppressedSpeech=%s suppressedCancel=%s",
        generation, reason, state.get("phase"), state.get("target_hwnd", 0),
        state.get("title_text", "") or state.get("title_hint", ""),
        state.get("suppressed_speech", 0), state.get("suppressed_cancel", 0),
    )
    _window_focus_state = None


def _window_focus_finish_guard(generation):
    state = _window_focus_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if state.get("phase") != "focus_delivered":
        return
    now = time.monotonic()
    guard_until = float(state.get("focus_guard_until", 0.0) or 0.0)
    if now < guard_until:
        core.callLater(max(1, int((guard_until - now) * 1000)), _window_focus_finish_guard, generation)
        return
    _window_focus_finish(generation, "focus speech guard elapsed")


def _window_focus_timeout(generation):
    state = _window_focus_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if state.get("phase") != "focus_delivered":
        _window_focus_finish(generation, "focus capture timeout")


def _window_focus_extract_focus_sequence(sequence, state):
    frozen = _freeze_focus_speech_sequence(sequence)
    if not frozen:
        return []
    title = _window_focus_title_norm(state.get("title_text") or state.get("title_hint"))
    result = []
    dropping_prefix = True
    for item in frozen:
        if not isinstance(item, str):
            if result:
                result.append(item)
            continue
        value = item.strip()
        if not value:
            continue
        norm = _window_focus_title_norm(value)
        if dropping_prefix and title and norm == title:
            continue
        if dropping_prefix and norm == "window":
            continue
        dropping_prefix = False
        result.append(item)
    if not result or not _focus_sequence_is_meaningful(result):
        return []
    norms = [_window_focus_title_norm(item) for item in _plain_strings(result)]
    if norms and all(item in {title, "window"} for item in norms):
        return []
    return result


def _window_focus_capture_current_focus(generation):
    state = _window_focus_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return False
    captured = _focus_hierarchy_capture_current_object(
        state,
        source="ordinary delivery-time focus",
        expected_generation=generation,
    )
    if captured:
        log.info(
            "Captured ordinary hierarchical focus from current NVDA focus: "
            "generation=%s target=%s context=%r leaf=%r",
            generation,
            state.get("target_hwnd", 0),
            _plain_strings(state.get("focus_context_sequence") or []),
            _plain_strings(state.get("focus_leaf_sequence") or []),
        )
    return captured

def _window_focus_prune_stale_tree_context_for_editable(state, sequence):
    return _focus_policy_call("prune_focus_context", state, sequence, default=sequence)


def _window_focus_strip_top_level_dialog_prefix(sequence, state):
    """Remove a repeated top-level caption/window/dialog prefix from focus speech."""
    frozen = _freeze_focus_speech_sequence(sequence)
    if not frozen:
        return []
    title = _window_focus_title_norm(
        state.get("title_text") or state.get("title_hint") or ""
    )
    result = []
    dropping = True
    for item in frozen:
        if not isinstance(item, str):
            if result:
                result.append(item)
            continue
        value = item.strip()
        if not value:
            continue
        norm = _window_focus_title_norm(value.rstrip(". "))
        if dropping and title and norm == title:
            continue
        if dropping and norm in {"window", "dialog"}:
            continue
        dropping = False
        result.append(item)
    return result


def _window_focus_compose_dialog_presentation(state, sequence):
    """Return one title + dialog + focus utterance for a fresh dialog foreground."""
    remainder = _window_focus_strip_top_level_dialog_prefix(sequence, state)
    title = (state.get("title_text") or state.get("title_hint") or "").strip()
    result = []
    if title:
        result.append(title)
    result.append("dialog.")
    result.extend(remainder)
    return result


def _window_focus_target_is_terminal(target_hwnd):
    """Return True when the target is a native/modern console terminal."""
    target_hwnd = int(target_hwnd or 0)
    if not target_hwnd:
        return False
    cls = _window_class_name(target_hwnd)
    if cls in {
        "consolewindowclass",
        "cascadia_hosting_window_class",
        "pseudo_console_window",
    }:
        return True
    try:
        obj = api.getFocusObject()
        Role = getattr(controlTypes, "Role", None)
        terminal_role = getattr(Role, "TERMINAL", None) if Role is not None else None
        return bool(
            obj is not None
            and terminal_role is not None
            and getattr(obj, "role", None) == terminal_role
            and int(_root_window_handle(obj) or 0) == target_hwnd
        )
    except Exception:
        return False


def _window_focus_terminal_token_norm(value):
    """Normalize terminal-role scaffolding without changing real terminal text."""
    value = " ".join(str(value or "").split()).casefold().strip()
    # Deterministic focus composition can add sentence punctuation to role
    # tokens (for example ``terminal.``). That punctuation must not turn a
    # transient ``terminal, blank`` placeholder into apparently useful output.
    return value.rstrip(" .,:;")


def _window_focus_sequence_is_terminal_blank(sequence, target_hwnd):
    if not _window_focus_target_is_terminal(target_hwnd):
        return False
    values = [
        _window_focus_terminal_token_norm(value)
        for value in _plain_strings(sequence)
        if str(value or "").strip()
    ]
    if "blank" not in values:
        return False
    structural = {
        "terminal", "blank", "edit", "editable text", "multi line",
        "pane", "window",
    }
    return not [value for value in values if value not in structural]


def _window_focus_sequence_is_terminal_live_output(sequence, target_hwnd):
    """Return True for real output from the focused native terminal.

    A new console can first expose ``terminal, blank`` and then publish SSH
    banners, fingerprints, password prompts, or the shell prompt milliseconds
    later. Those later lines are live terminal output, not duplicate focus
    chatter, and must survive the deterministic focus guard.
    """
    if not _window_focus_target_is_terminal(target_hwnd):
        return False
    structural = {
        "terminal", "blank", "edit", "editable text", "multi line",
        "pane", "window",
    }
    title = _window_focus_title_norm(_window_text(target_hwnd) or "")
    for value in _plain_strings(sequence):
        raw = " ".join(
            str(value or "").replace("\r", " ").replace("\n", " ").split()
        )
        if not raw:
            continue
        if raw.startswith("\x01MT"):
            continue
        if _window_focus_terminal_token_norm(raw) in structural:
            continue
        if title and _window_focus_title_norm(raw.rstrip(". ")) == title:
            continue
        return True
    return False


def _window_focus_buffer_terminal_startup_output(state, sequence, args, kwargs):
    """Queue native terminal output until title/focus ordering is established."""
    state.setdefault("terminal_startup_output_queue", []).append(
        (list(sequence), tuple(args), dict(kwargs))
    )


def _window_focus_sequence_has_powershell_prompt(sequence, target_hwnd):
    if not _window_focus_target_is_terminal(target_hwnd):
        return False
    for value in _plain_strings(sequence):
        line = " ".join(str(value or "").replace("\r", " " ).replace("\n", " " ).split())
        if re.match(r"(?i)^PS(?:\s+.+)?\s*>$", line):
            return True
    return False


def _window_focus_capture_live_output(state, sequence):
    return _focus_policy_call("capture_live_output", state, sequence)


def _window_focus_allow_live_output(state, sequence):
    return _focus_policy_call("allow_live_output", state, sequence, default=False)


def _window_focus_live_output_presentation(state, sequence):
    return _focus_policy_call("live_output_presentation", state, sequence, default=[(list(sequence), (), {})])






def _window_focus_try_deliver(generation):
    state = _window_focus_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if state.get("phase") != "title_wait_focus":
        return
    if _native_menu_handling_active():
        _yield_native_menu_focus_speech("native menu before delayed focus delivery")
        return
    target = int(state.get("target_hwnd", 0) or 0)
    try:
        if int(winUser.getForegroundWindow() or 0) != target:
            _window_focus_finish(generation, "foreground changed before focus delivery")
            return
    except Exception:
        pass

    if _mirrorfolder_sync_quiet_target(target):
        # Do not turn the temporary window's caption into a fallback focus leaf.
        state["phase"] = "focus_delivered"
        state["focus_sequence"] = []
        state["focus_guard_until"] = time.monotonic() + WINDOW_FOCUS_POST_SAFETY_MS / 1000.0
        core.callLater(WINDOW_FOCUS_POST_SAFETY_MS, _window_focus_finish_guard, generation)
        return

    not_before = float(state.get("focus_not_before", 0.0) or 0.0)
    sequence = _focus_hierarchy_ready(
        state,
        not_before,
        _window_focus_try_deliver,
        generation,
    )
    if not sequence:
        return

    sequence = _window_focus_prune_stale_tree_context_for_editable(state, sequence)

    if state.get("dialog_mode"):
        if state.get("announce_title", True):
            sequence = _window_focus_compose_dialog_presentation(state, sequence)
        else:
            # Returning to an existing owner dialog: the owner caption/dialog role
            # is already known. Announce only its restored focused context.
            sequence = _window_focus_strip_top_level_dialog_prefix(sequence, state)
            if not sequence:
                return

    terminal_startup_packets = []
    if _window_focus_target_is_terminal(target):
        terminal_startup_packets = list(
            state.get("terminal_startup_output_queue") or []
        )

    if _window_focus_sequence_is_terminal_blank(sequence, target) and not terminal_startup_packets:
        now = time.monotonic()
        held_at = float(state.get("terminal_blank_hold_started_at", 0.0) or 0.0)
        if not held_at:
            state["terminal_blank_hold_started_at"] = now
            held_at = now
            log.info(
                "Holding terminal blank placeholder for prompt settle: "
                "generation=%s target=%s holdMs=%s startupFix=%s",
                generation, target, WINDOW_FOCUS_TERMINAL_BLANK_HOLD_MS,
                WINDOW_FOCUS_TERMINAL_OUTPUT_FIX_BUILD,
            )
        elapsed_ms = int(max(0.0, now - held_at) * 1000)
        if elapsed_ms < WINDOW_FOCUS_TERMINAL_BLANK_HOLD_MS:
            core.callLater(
                max(10, WINDOW_FOCUS_TERMINAL_BLANK_HOLD_MS - elapsed_ms),
                _window_focus_try_deliver,
                generation,
            )
            return

    if terminal_startup_packets:
        # Replace the transient blank placeholder with the exact native packets
        # already emitted by the console. Preserve their original speech args
        # and ordering; subsequent terminal output is passed through live below.
        state["terminal_startup_output_queue"] = []
        packets = terminal_startup_packets
        sequence = [item for packet, _, _ in packets for item in packet]
        log.info(
            "Replacing terminal startup placeholder with buffered native output: "
            "generation=%s target=%s packets=%s startupFix=%s speech=%r",
            generation, target, len(packets), WINDOW_FOCUS_TERMINAL_OUTPUT_FIX_BUILD,
            _plain_strings(sequence),
        )
    else:
        _window_focus_capture_live_output(state, sequence)
        packets = _window_focus_live_output_presentation(state, sequence)
    sequence = [item for packet, _, _ in packets for item in packet]
    state["focus_sequence"] = list(sequence)
    state["phase"] = "focus_delivered"
    duration_ms = _estimate_alt_tab_speech_ms(sequence)
    guard_start = time.monotonic()
    if state.get("policy_focus_immediate"):
        # Only cancellation protection uses this estimate. The row has already
        # been accepted and is queued now, directly behind the unfinished title.
        guard_start = max(guard_start, float(state.get("segment_end_at", 0.0) or 0.0))
    state["focus_guard_until"] = guard_start + (duration_ms + WINDOW_FOCUS_POST_SAFETY_MS) / 1000.0
    log.info(
        "Ordinary hierarchical window focus spoken: generation=%s target=%s source=%s "
        "durationMs=%s context=%r leaf=%r nativeTree=%r speech=%r",
        generation,
        target,
        state.get("source", "foreground"),
        duration_ms,
        _plain_strings(state.get("focus_context_sequence") or []),
        _plain_strings(state.get("focus_leaf_sequence") or []),
        _plain_strings(state.get("focus_native_tree_sequence") or []),
        _plain_strings(sequence),
    )
    for packet, args, kwargs in packets:
        _orig_speak(packet, *args, **kwargs)
    core.callLater(duration_ms + WINDOW_FOCUS_POST_SAFETY_MS, _window_focus_finish_guard, generation)

def _mirrorfolder_sync_quiet_target(hwnd):
    """Identify only the two transient windows seen during the sync hotkey."""
    started = getattr(globalVars, "_conceptSphereMirrorFolderSyncAt", None)
    if started is None or not hwnd or not (0 <= time.monotonic() - started < 12.0):
        return False
    title = (_window_text(hwnd) or "").strip().casefold()
    cls = (_window_class_name(hwnd) or "").casefold()
    if title.startswith("mirrorfolder") and cls.startswith("mfui_windows_"):
        globalVars._conceptSphereMirrorFolderFocusSeenAt = started
        return True
    return (
        getattr(globalVars, "_conceptSphereMirrorFolderFocusSeenAt", None) == started
        and title == "veskeyboardbacklightobjectwnd"
        and cls.startswith("atl:")
    )


def _mirrorfolder_sync_raw_caption(sequence):
    if getattr(globalVars, "_conceptSphereMirrorFolderSyncAt", None) is None:
        return False
    started = globalVars._conceptSphereMirrorFolderSyncAt
    if not (0 <= time.monotonic() - started < 12.0):
        return False
    hwnd = int(winUser.getForegroundWindow() or 0)
    if not _mirrorfolder_sync_quiet_target(hwnd):
        return False
    title = (_window_text(hwnd) or "").strip().rstrip(".").casefold()
    text = [s.strip().rstrip(".").casefold() for s in _plain_strings(sequence)]
    return bool(title and title in text and all(t in {title, "window"} for t in text))


def _window_focus_speak_title(generation, title, source, remainder=None):
    state = _window_focus_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if _native_menu_handling_active():
        _yield_native_menu_focus_speech("native menu before window title")
        return
    title = (title or "").strip()
    if not title or _window_focus_title_is_transient_executable_path(title):
        return
    state["title_text"] = title
    state["phase"] = "title_wait_focus"
    quiet_mirror_title = _mirrorfolder_sync_quiet_target(state.get("target_hwnd", 0))
    duration_ms = 0 if quiet_mirror_title else _estimate_alt_tab_transition_ms([title])
    state["segment_end_at"] = time.monotonic() + duration_ms / 1000.0
    state["focus_not_before"] = state["segment_end_at"] + WINDOW_FOCUS_GAP_MS / 1000.0
    if remainder:
        candidate = _window_focus_extract_focus_sequence(remainder, state)
        if candidate:
            _focus_hierarchy_consider(
                state,
                candidate,
                source="native title remainder",
            )
    if state.get("dialog_mode") and WINDOW_FOCUS_DIALOG_SINGLE_OWNER:
        # A dialog caption is not a separate window announcement. Buffer it and
        # emit it once together with dialog context + focused content. This keeps
        # native ``<title>, dialog`` and our Win32 caption fallback from becoming
        # two audible title events.
        state["segment_end_at"] = time.monotonic()
        state["focus_not_before"] = state["segment_end_at"] + WINDOW_FOCUS_GAP_MS / 1000.0
        log.info(
            "Buffered dialog title for single-owner presentation: generation=%s "
            "target=%s source=%s title=%r",
            generation, state.get("target_hwnd", 0), source, title,
        )
        core.callLater(WINDOW_FOCUS_GAP_MS, _window_focus_try_deliver, generation)
        core.callLater(
            WINDOW_FOCUS_GAP_MS + WINDOW_FOCUS_CAPTURE_HARD_MS,
            _window_focus_timeout,
            generation,
        )
        return

    if quiet_mirror_title:
        log.info("Suppressed transient MirrorFolder sync caption: %r", title)
    else:
        log.info(
            "Ordinary window title spoken: generation=%s target=%s source=%s transitionMs=%s title=%r",
            generation, state.get("target_hwnd", 0), source, duration_ms, title,
        )
        _orig_speak([title])
    delay_ms = 0 if _policy_queue_focus_immediately(state) else duration_ms + WINDOW_FOCUS_GAP_MS
    core.callLater(delay_ms, _window_focus_try_deliver, generation)
    # Do not let the focus-capture timeout run while a long title is still
    # speaking. The hard capture budget begins only after the title+gap gate.
    core.callLater(
        duration_ms + WINDOW_FOCUS_GAP_MS + WINDOW_FOCUS_CAPTURE_HARD_MS,
        _window_focus_timeout,
        generation,
    )


def _window_focus_title_fallback(generation, attempt=0):
    state = _window_focus_state
    if state is None or int(state.get("generation", 0)) != int(generation):
        return
    if state.get("phase") != "await_title":
        return
    target = int(state.get("target_hwnd", 0) or 0)
    try:
        if int(winUser.getForegroundWindow() or 0) != target:
            _window_focus_finish(generation, "foreground changed before title")
            return
    except Exception:
        pass
    title = (_window_text(target) or "").strip()
    if title and not _window_focus_title_is_transient_executable_path(title):
        _window_focus_speak_title(generation, title, "Win32 title fallback")
        return
    if attempt < WINDOW_FOCUS_TITLE_MAX_ATTEMPTS:
        core.callLater(WINDOW_FOCUS_TITLE_RETRY_MS, _window_focus_title_fallback, generation, attempt + 1)
        return
    _window_focus_finish(generation, "no stable window title")


def _start_window_focus_transaction(hwnd, source="foreground", announce_title=True):
    if _foreground_application_owns_focus_speech():
        _yield_application_focus_speech()
        return False
    global _window_focus_generation, _window_focus_state
    hwnd = int(hwnd or 0)
    if _native_menu_handling_active(hwnd):
        _yield_native_menu_focus_speech("native menu foreground")
        log.info(
            "Skipped ordinary window focus transaction for active native menu: target=%s source=%s",
            hwnd, source,
        )
        return False
    if _active_standard_dialog_hwnd(hwnd) or _native_nvda_dialog_handling_active(hwnd) or (
        _last_native_dialog_root and _last_observed_foreground_hwnd == _last_native_dialog_root
    ):
        old = _window_focus_state
        if old is not None:
            _window_focus_finish(
                int(old.get("generation", 0) or 0),
                "native NVDA dialog foreground",
            )
        log.info(
            "Skipped ordinary window focus transaction for native dialog transition: "
            "source=%s target=%s class=%r title=%r",
            source,
            hwnd,
            _window_class_name(hwnd),
            _window_text(hwnd),
        )
        return False
    if not _window_focus_target_is_eligible(hwnd):
        return False
    old = _window_focus_state
    if (old is not None and int(old.get("target_hwnd", 0) or 0) == hwnd
            and old.get("awaiting_foreground_event")):
        old.pop("awaiting_foreground_event", None)
        return True
    if old is not None:
        old_generation = int(old.get("generation", 0) or 0)
        _release_focus_transition_vbuf_guard(old, "superseded by another foreground")
        _window_focus_state = None
        log.info(
            "Ordinary window focus superseded: oldGeneration=%s oldTarget=%s newTarget=%s",
            old_generation, old.get("target_hwnd", 0), hwnd,
        )
        try:
            if _orig_cancel_speech is not None:
                _orig_cancel_speech()
        except Exception:
            pass
    _window_focus_generation += 1
    generation = _window_focus_generation
    dialog_mode = bool(_window_is_dialog_like(hwnd))
    title_hint = (_window_text(hwnd) or "").strip()
    _window_focus_state = {
        "generation": generation,
        "phase": "await_title" if announce_title else "title_wait_focus",
        "source": source,
        "target_hwnd": hwnd,
        "target_pid": int(_window_process_id(hwnd) or 0),
        "title_hint": title_hint,
        "title_text": title_hint if not announce_title else "",
        "announce_title": bool(announce_title),
        "dialog_mode": dialog_mode,
        "focus_sequence": [],
        "focus_candidate_at": 0.0,
        "focus_context_sequence": [],
        "focus_context_at": 0.0,
        "focus_leaf_sequence": [],
        "focus_leaf_score": -100000,
        "focus_leaf_at": 0.0,
        "focus_leaf_source": "",
        "focus_weak_sequence": [],
        "focus_weak_at": 0.0,
        "focus_native_tree_sequence": [],
        "focus_native_tree_at": 0.0,
        "focus_native_tree_source": "",
        "focus_native_tree_has_leaf": False,
        "focus_not_before": 0.0,
        "focus_guard_until": 0.0,
        "descendant_restore_pending": False,
        "descendant_restore_done": False,
        "descendant_restore_attempts": 0,
        "suppressed_speech": 0,
        "suppressed_cancel": 0,
        "started_at": time.monotonic(),
        "vbuf_guard_token": None,
    }
    _window_focus_state["vbuf_guard_token"] = _arm_focus_transition_vbuf_guard(
        "window-focus",
        generation,
    )
    log.info(
        "Ordinary window focus transaction armed: generation=%s source=%s target=%s "
        "class=%r titleHint=%r dialogMode=%s announceTitle=%s",
        generation, source, hwnd, _window_class_name(hwnd),
        _window_focus_state["title_hint"], dialog_mode, bool(announce_title),
    )
    if announce_title:
        core.callLater(WINDOW_FOCUS_TITLE_RETRY_MS, _window_focus_title_fallback, generation, 0)
    else:
        # Own the returned-focus speech immediately, but skip the already-known
        # owner caption. Delivery-time focus capture supplies the real descendant.
        _window_focus_state["focus_not_before"] = (
            time.monotonic() + WINDOW_FOCUS_GAP_MS / 1000.0
        )
        core.callLater(WINDOW_FOCUS_GAP_MS, _window_focus_try_deliver, generation)
        core.callLater(
            WINDOW_FOCUS_GAP_MS + WINDOW_FOCUS_CAPTURE_HARD_MS,
            _window_focus_timeout,
            generation,
        )
    return True


def _abort_window_focus_for_user_input(reason):
    state = _window_focus_state
    if state is not None:
        _window_focus_finish(int(state.get("generation", 0) or 0), "user input: " + reason)


def _handle_window_focus_speech(sequence, args, kwargs):
    state = _window_focus_state
    if state is None:
        return False, None
    if _native_menu_handling_active():
        _yield_native_menu_focus_speech("native menu focus speech")
        return False, None
    first = _first_string(sequence)
    if isinstance(first, str) and first.startswith("\x01MT"):
        return False, None
    generation = int(state.get("generation", 0) or 0)
    target = int(state.get("target_hwnd", 0) or 0)
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0
    if foreground and foreground != target:
        # An application policy can recognize replacement of its own process.
        if (_focus_policy_call("replacement_foreground", state, foreground, target, default=False)
                and _start_window_focus_transaction(foreground, "speech before foreground event")):
            _window_focus_state["awaiting_foreground_event"] = True
            return _handle_window_focus_speech(sequence, args, kwargs)
        _window_focus_finish(generation, "foreground changed while capturing speech")
        return False, None
    phase = state.get("phase")
    if phase in {"await_title", "title_wait_focus"}:
        if _window_focus_sequence_is_terminal_live_output(sequence, target):
            _window_focus_buffer_terminal_startup_output(
                state, sequence, args, kwargs
            )
            log.info(
                "Buffered native terminal startup output before ordinary focus delivery: "
                "generation=%s target=%s phase=%s startupFix=%s speech=%r",
                generation, target, phase, WINDOW_FOCUS_TERMINAL_OUTPUT_FIX_BUILD,
                _plain_strings(sequence),
            )
            if phase == "title_wait_focus":
                _window_focus_try_deliver(generation)
            return True, None
        _window_focus_capture_live_output(state, ())
        if _window_focus_allow_live_output(state, sequence):
            context = state["live_output_context"]
            state.setdefault("live_output_queue", []).append(
                (context.get("last_match_offset", 0), list(sequence), tuple(args), dict(kwargs))
            )
            log.info(
                "Buffered live terminal output before ordinary focus delivery: "
                "generation=%s target=%s phase=%s speech=%r",
                generation, target, phase, _plain_strings(sequence),
            )
            if phase == "title_wait_focus":
                _window_focus_try_deliver(generation)
            return True, None
    if phase == "focus_delivered":
        if _window_focus_sequence_is_terminal_live_output(sequence, target):
            log.info(
                "Preserved native terminal output during ordinary window focus guard: "
                "generation=%s target=%s startupFix=%s speech=%r",
                generation, target, WINDOW_FOCUS_TERMINAL_OUTPUT_FIX_BUILD,
                _plain_strings(sequence),
            )
            # Output produced by the focused terminal is not focus chatter.
            # Extend cancellation protection so consecutive SSH/banner lines
            # queue naturally, while explicit user input still ends the guard.
            state["focus_guard_until"] = max(
                time.monotonic(), float(state.get("focus_guard_until", 0.0) or 0.0)
            ) + _estimate_alt_tab_speech_ms(sequence) / 1000.0
            return True, _orig_speak(sequence, *args, **kwargs)
        if _window_focus_allow_live_output(state, sequence):
            log.info(
                "Preserved live terminal output during ordinary window focus guard: "
                "generation=%s target=%s speech=%r",
                generation, target, _plain_strings(sequence),
            )
            # Protect the newly queued line as well as the initial focus speech.
            # Explicit input still aborts this transaction immediately.
            state["focus_guard_until"] = max(
                time.monotonic(), float(state.get("focus_guard_until", 0.0) or 0.0)
            ) + _estimate_alt_tab_speech_ms(sequence) / 1000.0
            return True, _orig_speak(sequence, *args, **kwargs)
        if _window_focus_sequence_has_powershell_prompt(sequence, target):
            log.info(
                "Preserved late PowerShell prompt during ordinary window focus guard: "
                "generation=%s target=%s speech=%r",
                generation, target, _plain_strings(sequence),
            )
            _window_focus_finish(generation, "late PowerShell prompt preserved")
            return True, _orig_speak(sequence, *args, **kwargs)
        if time.monotonic() < float(state.get("focus_guard_until", 0.0) or 0.0):
            state["suppressed_speech"] += 1
            log.info(
                "Suppressed late native speech during ordinary window focus guard: generation=%s speech=%r",
                generation, _plain_strings(sequence),
            )
            return True, None
        _window_focus_finish(generation, "focus guard elapsed before late speech")
        return False, None
    if _is_executable_path_window_speech(sequence):
        state["suppressed_speech"] += 1
        log.info(
            "Suppressed transient executable-path title inside ordinary window transaction: generation=%s speech=%r",
            generation, _plain_strings(sequence),
        )
        return True, None
    frozen = _freeze_focus_speech_sequence(sequence)
    strings = _plain_strings(frozen)
    title_hint = _window_focus_title_norm(state.get("title_text") or state.get("title_hint") or _window_text(target))
    if phase == "await_title" and strings:
        first_norm = _window_focus_title_norm(strings[0])
        current_title = _window_focus_title_norm(_window_text(target))
        if first_norm and first_norm in {title_hint, current_title}:
            remainder = []
            seen_title = False
            for item in frozen:
                if isinstance(item, str):
                    item_text = item.strip()
                    if not item_text:
                        continue
                    item_norm = _window_focus_title_norm(item_text)
                    if not seen_title and item_norm == first_norm:
                        seen_title = True
                        continue
                    if seen_title and item_norm == "window":
                        continue
                if seen_title:
                    remainder.append(item)
            state["suppressed_speech"] += 1
            _window_focus_speak_title(generation, strings[0], "native foreground speech", remainder)
            return True, None
    candidate = _window_focus_extract_focus_sequence(frozen, state)
    if candidate:
        _focus_hierarchy_consider(
            state,
            candidate,
            source="native ordinary window speech",
        )
        _focus_hierarchy_capture_native_document_tree(
            state,
            candidate,
            source="native ordinary window speech",
        )
        state["focus_candidate_at"] = time.monotonic()
        state["suppressed_speech"] += 1
        log.info(
            "Captured ordinary window focus fragment: generation=%s target=%s phase=%s "
            "kind=%s context=%r leaf=%r native=%r",
            generation,
            target,
            phase,
            _focus_hierarchy_sequence_kind(candidate, target),
            _plain_strings(state.get("focus_context_sequence") or []),
            _plain_strings(state.get("focus_leaf_sequence") or []),
            _plain_strings(candidate),
        )
        _window_focus_try_deliver(generation)
        return True, None
    state["suppressed_speech"] += 1
    return True, None



def _foreground_application_owns_focus_speech(hwnd=None, sequence=()):
    """Yield to application-owned speech using HWND metadata, not cross-add-on calls."""
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
        if not foreground or (hwnd is not None and int(hwnd or 0) != foreground):
            return False
        current, seen = foreground, set()
        pid = _window_process_id(foreground)
        if not pid:
            return False
        get_owner = ctypes.WINFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint)(
            ('GetWindow', ctypes.windll.user32))
        for _ in range(16):
            if not current or current in seen or _window_process_id(current) != pid:
                break
            seen.add(current)
            if _application_owns_focus_speech(current):
                return (int(winUser.getForegroundWindow() or 0) == foreground
                        and _window_process_id(foreground) == pid)
            current = int(get_owner(current, 4) or 0)
        switcher = _alt_tab_is_switcher_hwnd(foreground)
        dialog = _window_class_name(foreground).casefold() == '#32770'
        if not switcher and not dialog:
            return False
        state = _alt_tab_state or {}
        title = _alt_tab_split_initial_sequence(sequence)[2] if switcher and sequence else ''
        title = title or state.get('switcher_title_hint', '') or state.get('title_text', '')
        normalized = _alt_tab_text_norm(title)
        if switcher and not normalized:
            return False
        matched = []
        callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        @callback_type
        def visit(candidate, unused):
            candidate = int(candidate or 0)
            if _application_owns_focus_speech(candidate) and (
                (dialog and _window_process_id(candidate) == pid)
                or (switcher and _alt_tab_text_norm(_window_text(candidate)) == normalized)
            ):
                matched.append(candidate)
            return True
        ctypes.windll.user32.EnumWindows(visit, 0)
        return (len(matched) == 1 and int(winUser.getForegroundWindow() or 0) == foreground
                and _window_process_id(foreground) == pid)
    except Exception:
        return False


def _yield_application_focus_speech():
    """Retire generic callbacks when an application owns its focus presentation."""
    global _last_observed_foreground_hwnd, _startup_focus_restore_generation
    global _startup_focus_restore_pending
    for state, finish in ((_alt_tab_state, _finish_alt_tab_transaction),
                          (_window_focus_state, _window_focus_finish)):
        if state is not None:
            finish(int(state.get("generation", 0)), "application owns focus speech")
    if _startup_focus_restore_pending or _startup_speech_guard_active():
        _startup_focus_restore_generation += 1
        _startup_focus_restore_pending = False
        _finish_startup_speech_guard(_startup_speech_guard_generation, "application owns startup speech")
    state = _deterministic_restore_state
    if state is not None:
        _finish_deterministic_restore(int(state.get("generation", 0)), "application owns restoration speech")
    for token, state in tuple(_restore_transactions.items()):
        if _foreground_application_owns_focus_speech(int(state.get("hwnd", 0) or 0)):
            _drop_restore_transaction(token, "application owns restoration speech")
    _last_observed_foreground_hwnd = int(winUser.getForegroundWindow() or 0)


def _cancel_speech(*args, **kwargs):
    """Protect focus handoffs, except an explicit physical Ctrl interrupt."""
    if _foreground_application_owns_focus_speech():
        _yield_application_focus_speech()
        return _orig_cancel_speech(*args, **kwargs)
    if not _minitray_menu_waiting_for_navigation and _native_nvda_dialog_handling_active():
        return _orig_cancel_speech(*args, **kwargs)
    if _native_menu_handling_active():
        _yield_native_menu_focus_speech("native menu cancellation")
        return _orig_cancel_speech(*args, **kwargs)
    # A newly pressed physical Alt takes menu ownership. The Alt release
    # belonging to Alt+Tab never arms this short bypass.
    if time.monotonic() < _physical_alt_interrupt_until:
        return _orig_cancel_speech(*args, **kwargs)
    # MiniTray control gestures can arm a restore while Ctrl from that same
    # gesture is still physically down.  That *triggering* Ctrl is not a new
    # stop-speech command and must not cancel the title a few milliseconds later.
    # Once it is released, a new Ctrl press again cancels immediately.
    det_state = _deterministic_restore_state
    if _control_key_is_down() and _minitray_trigger_ctrl_guard_active(det_state):
        det_state["suppressed_trigger_ctrl_cancel"] = int(
            det_state.get("suppressed_trigger_ctrl_cancel", 0) or 0
        ) + 1
        log.info(
            "Suppressed cancellation from MiniTray triggering Ctrl: "
            "generation=%s hwnd=%s phase=%s count=%s",
            det_state.get("generation", 0),
            det_state.get("hwnd", 0),
            det_state.get("phase", ""),
            det_state.get("suppressed_trigger_ctrl_cancel", 0),
        )
        return


    # A focused appModule may identify the *currently held* Ctrl as the modifier
    # that caused its own focus handoff (for example an application panel shortcut).  Give
    # that narrow hook priority over the generic physical-Ctrl interrupt rule.
    # The appModule releases this guard as soon as Ctrl goes up, so a genuinely
    # new standalone Ctrl press still stops speech immediately.
    if (
        _control_key_is_down()
        and _notify_focused_appmodule_physical_ctrl_cancel_speech()
    ):
        log.info(
            "Suppressed cancellation from focused appModule triggering Ctrl"
        )
        return

    # Ctrl is NVDA's standard stop-speech key.  Do this before every remaining
    # protective handoff guard so a genuinely new Ctrl press can always
    # interrupt a long title immediately.
    if _control_key_is_down():
        _focus_policy_call("cancel_pending_focus", _alt_tab_state)
        if _policy_queue_focus_immediately(_window_focus_state):
            _window_focus_state["policy_focus_cancelled"] = True
        log.info(
            "Physical Ctrl allowed immediate speech cancellation through focus guards: "
            "altTabGeneration=%s altTabPhase=%s windowGeneration=%s windowPhase=%s",
            int((_alt_tab_state or {}).get("generation", 0) or 0),
            (_alt_tab_state or {}).get("phase", ""),
            int((_window_focus_state or {}).get("generation", 0) or 0),
            (_window_focus_state or {}).get("phase", ""),
        )
        return _orig_cancel_speech(*args, **kwargs)

    if _nvda_exit_speech_guard_active():
        # Shutdown should be allowed to terminate any utterance immediately;
        # only *new* teardown speech is suppressed by _speak.
        return _orig_cancel_speech(*args, **kwargs)
    if _minitray_menu_waiting_for_navigation:
        # MTMENU owns the direct first-row utterance. Native popup focus churn
        # must not cancel it before its speech callback releases normal handling.
        log.info("Suppressed native cancellation during MiniTray direct first-item speech")
        return
    if _startup_speech_guard_active():
        log.info("Suppressed native cancellation during NVDA startup focus guard")
        return
    if _modal_followup_watch_active():
        log.info("Suppressed native cancellation during nested modal handoff")
        return
    alt_state = _alt_tab_state
    if alt_state is not None:
        phase = alt_state.get("phase")
        if phase != "focus_delivered" or time.monotonic() < float(
            alt_state.get("focus_guard_until", 0.0) or 0.0
        ):
            alt_state["suppressed_cancel"] = alt_state.get("suppressed_cancel", 0) + 1
            log.info(
                "Suppressed native cancellation during Alt+Tab transaction: "
                "generation=%s phase=%s",
                alt_state.get("generation"),
                phase,
            )
            return

    window_state = _window_focus_state
    if window_state is not None:
        phase = window_state.get("phase")
        if phase in {"title_wait_focus", "focus_delivered"}:
            if phase != "focus_delivered" or time.monotonic() < float(
                window_state.get("focus_guard_until", 0.0) or 0.0
            ):
                window_state["suppressed_cancel"] = window_state.get("suppressed_cancel", 0) + 1
                log.info(
                    "Suppressed native cancellation during ordinary window focus transaction: generation=%s phase=%s",
                    window_state.get("generation"), phase,
                )
                return
    # Once the deterministic restore utterance has started, protect it until its
    # estimated speech-duration guard expires even if a stale shell/tray focus
    # event temporarily changes the Win32 foreground HWND. A genuine user input
    # explicitly ends this guard in _recordInputGesture before normal NVDA
    # speech resumes.
    det_state = _deterministic_restore_state
    if det_state is not None and det_state.get("phase") == "delivered":
        now = time.monotonic()
        if now < float(det_state.get("post_suppress_until", 0.0) or 0.0):
            log.info(
                "Suppressed native cancellation during deterministic restore post guard: "
                "targetHwnd=%s",
                det_state.get("hwnd", 0),
            )
            return

    try:
        foreground_hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground_hwnd = 0

    det_state = _deterministic_restore_state_for_hwnd(foreground_hwnd)
    if det_state is not None and det_state.get("phase") == "capturing":
        log.info(
            "Suppressed native cancellation during deterministic restore: hwnd=%s phase=%s",
            foreground_hwnd,
            det_state.get("phase"),
        )
        return

    if _native_restore_passthrough_active():
        return _orig_cancel_speech(*args, **kwargs)

    restore_state = _restore_transaction_for_hwnd(foreground_hwnd)
    if restore_state is not None:
        restore_state["suppressed_cancel"] = (
            restore_state.get("suppressed_cancel", 0) + 1
        )
        log.info(
            "Discarded native cancellation during MiniTray restore transaction: "
            "token=%s hwnd=%s phase=%s",
            restore_state.get("token"),
            foreground_hwnd,
            restore_state.get("phase"),
        )
        return

    # Application-specific activation transactions can request a very short
    # cancellation guard through the generic appModule extension point.  Edge
    # uses this for Download button activation so Space/Enter does not chop the
    # already-speaking button name before its status announcement can be queued.
    if _notify_focused_appmodule_cancel_speech():
        log.info("Suppressed native cancellation at focused appModule request")
        return

    return _orig_cancel_speech(*args, **kwargs)




def _window_text(hwnd):
    """Return a top-level Win32 title without relying on one NVDA backend."""
    if not hwnd:
        return ""
    try:
        length = int(ctypes.windll.user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        ctypes.windll.user32.GetWindowTextW(hwnd, buffer, length + 1)
        return buffer.value.strip()
    except Exception:
        return ""


def _window_exists(hwnd):
    if not hwnd:
        return False
    try:
        return bool(ctypes.windll.user32.IsWindow(int(hwnd)))
    except Exception:
        return False






def _window_class_name(hwnd):
    if not hwnd:
        return ""
    try:
        return (winUser.getClassName(int(hwnd)) or "").strip().casefold()
    except Exception:
        try:
            buffer = ctypes.create_unicode_buffer(256)
            ctypes.windll.user32.GetClassNameW(
                int(hwnd),
                buffer,
                len(buffer),
            )
            return buffer.value.strip().casefold()
        except Exception:
            return ""


def _window_process_name(hwnd):
    """Return a lowercase executable stem for a top-level HWND."""
    if not hwnd:
        return ""

    pid = ctypes.c_ulong(0)
    try:
        ctypes.windll.user32.GetWindowThreadProcessId(
            int(hwnd),
            ctypes.byref(pid),
        )
    except Exception:
        return ""
    if not pid.value:
        return ""

    process_query_limited_information = 0x1000
    handle = None
    try:
        open_process = ctypes.windll.kernel32.OpenProcess
        open_process.restype = ctypes.c_void_p
        handle = open_process(
            process_query_limited_information,
            False,
            int(pid.value),
        )
        if not handle:
            return ""

        buffer = ctypes.create_unicode_buffer(32768)
        size = ctypes.c_ulong(len(buffer))
        if not ctypes.windll.kernel32.QueryFullProcessImageNameW(
            ctypes.c_void_p(handle),
            0,
            buffer,
            ctypes.byref(size),
        ):
            return ""
        return os.path.splitext(os.path.basename(buffer.value))[0].casefold()
    except Exception:
        return ""
    finally:
        if handle:
            try:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
            except Exception:
                pass













































def _is_minitray_focus_bridge_hwnd(hwnd):
    """Return True only for MiniTray's private focus-transfer dialog."""
    try:
        hwnd = int(hwnd or 0)
    except Exception:
        hwnd = 0
    if not hwnd:
        return False

    try:
        title = _window_text(hwnd).strip().casefold()
    except Exception:
        title = ""
    if title != "minitray focus bridge":
        return False

    # The title is deliberately unique, but also verify the owning process when
    # available so an unrelated window with the same caption is not hidden.
    try:
        process_name = _window_process_name(hwnd)
    except Exception:
        process_name = ""
    return not process_name or process_name == "minitray"


def _is_minitray_focus_bridge_object(obj):
    """Identify the private bridge from any of its NVDA child objects."""
    if obj is None:
        return False
    try:
        root = int(_root_window_handle(obj) or 0)
    except Exception:
        root = 0
    if not root:
        try:
            root = int(getattr(obj, "windowHandle", 0) or 0)
        except Exception:
            root = 0
    return _is_minitray_focus_bridge_hwnd(root)


def _suppress_minitray_focus_bridge_event(obj, event_name):
    """Consume MiniTray's private bridge before NVDA can treat it as a dialog."""
    global _minitray_bridge_chatter_until

    if not _is_minitray_focus_bridge_object(obj):
        return False
    _minitray_bridge_chatter_until = max(
        _minitray_bridge_chatter_until,
        time.monotonic() + 1.0,
    )
    try:
        root = int(_root_window_handle(obj) or getattr(obj, "windowHandle", 0) or 0)
    except Exception:
        root = 0
    log.info(
        "Suppressed MiniTray focus bridge %s before native dialog handling: "
        "hwnd=%s object=%s",
        event_name,
        root,
        _focus_object_summary(obj),
    )
    return True


def _should_suppress_minitray_bridge_speech(sequence):
    """Drop only the hidden MiniTray focus bridge and its tiny ancestry burst."""
    global _minitray_bridge_chatter_until

    texts = _plain_strings(sequence)
    if not texts:
        return False

    now = time.monotonic()
    lowered = [text.casefold().strip() for text in texts]
    joined = " ".join(lowered)

    if "minitray focus bridge" in joined:
        _minitray_bridge_chatter_until = now + 1.0
        log.info("Suppressed MiniTray focus bridge announcement")
        return True

    if now >= _minitray_bridge_chatter_until:
        return False

    bridge_tokens = {
        "dialog",
        "window",
        "edit",
        "editable text",
        "blank",
    }
    if all(text in bridge_tokens for text in lowered):
        log.info("Suppressed MiniTray focus bridge ancestry: %r", texts)
        return True

    return False


def _minitray_menu_focus_is_active():
    """True while NVDA focus belongs to MiniTray's popup/dialog process."""
    try:
        obj = api.getFocusObject()
    except Exception:
        obj = None
    try:
        if obj is not None and _appName(obj) == "minitray":
            return True
    except Exception:
        pass
    try:
        root = int(_root_window_handle(obj) or 0) if obj is not None else 0
        if root and _window_process_name(root) == "minitray":
            return True
        title = _window_text(root).casefold() if root else ""
        if title == "minitray" or title.startswith("minitray "):
            return True
    except Exception:
        pass
    return False


def _minitray_menu_initial_item_finished():
    """Release native MiniTray popup speech after the protected first row."""
    global _minitray_menu_waiting_for_navigation
    global _minitray_menu_initial_speech_pending
    global _minitray_menu_direct_item_spoken

    _minitray_menu_waiting_for_navigation = False
    _minitray_menu_initial_speech_pending = None
    _minitray_menu_direct_item_spoken = False
    log.info("MiniTray direct first-item announcement completed")


def _minitray_first_item_name_from_native(sequence):
    """Return a clean initial popup item name, stripping only selection state."""
    texts = [text.strip() for text in _plain_strings(sequence) if text and text.strip()]
    if not texts:
        return ""
    state_words = {"selected", "not selected", "focused"}
    useful = [text for text in texts if text.casefold() not in state_words]
    if not useful:
        return ""
    # Initial MiniTray rows are single named ListBox items. Preserve the first
    # user-facing name and discard only NVDA's selection-state suffix.
    return useful[0]


def _should_suppress_compact_minitray_menu_scaffolding(sequence, args=(), kwargs=None):
    """Suppress MiniTray popup ancestry and native duplicate initial-item speech.

    The current MiniTray sends the already-selected first-row text in MTMENU, so
    the first useful thing heard is that row (for example "Microsoft Teams menu").
    Older MiniTray builds may send an empty/generic payload; in that case the
    first native ListBox item is normalized to its name and spoken without
    "selected" / "not selected".
    """
    global _minitray_compact_menu_until
    global _minitray_menu_waiting_for_navigation
    global _minitray_menu_initial_speech_pending
    global _minitray_menu_direct_item_spoken

    now = time.monotonic()
    texts = [text.strip() for text in _plain_strings(sequence) if text and text.strip()]
    lowered = [text.casefold() for text in texts]
    structural = lowered in (
        ["minitray", "dialog"],
        ["minitray menu", "list"],
        ["minitray menu"],
    )

    if _minitray_menu_waiting_for_navigation and _minitray_menu_focus_is_active():
        if structural:
            log.info(
                "Suppressed redundant MiniTray popup scaffolding during direct first-item speech: speech=%r",
                texts,
            )
            return True

        if texts:
            if not _minitray_menu_direct_item_spoken:
                # Compatibility fallback for an older MiniTray build or a GUI
                # control that could not expose its selected row to AHK. Use the
                # first native item packet, but strip only NVDA selection state.
                first_item = _minitray_first_item_name_from_native(sequence)
                if first_item:
                    _minitray_menu_direct_item_spoken = True
                    _minitray_menu_initial_speech_pending = True
                    _orig_speak([
                        first_item,
                        CallbackCommand(
                            _minitray_menu_initial_item_finished,
                            name="MiniTray fallback first item finished",
                        ),
                    ])
                    log.info(
                        "Recovered and spoke MiniTray first row from native focus without state: text=%r raw=%r",
                        first_item,
                        texts,
                    )
                    return True

            # When MTMENU already supplied the first row, all native popup speech
            # during this tiny protected slot is duplicate ancestry/state chatter.
            if _minitray_menu_initial_speech_pending is None:
                _minitray_menu_initial_speech_pending = True
                log.info(
                    "Suppressed native MiniTray initial-item duplicate/state speech: speech=%r",
                    texts,
                )
            else:
                log.info(
                    "Suppressed duplicate MiniTray opening speech: speech=%r",
                    texts,
                )
            return True

    if not _minitray_compact_menu_until or now >= _minitray_compact_menu_until:
        if _minitray_compact_menu_until:
            _minitray_compact_menu_until = 0.0
        return False

    if structural:
        log.info(
            "Suppressed redundant MiniTray popup scaffolding: speech=%r",
            texts,
        )
        return True
    return False

def _explicit_focus_handoff_active_for_background_gate():
    """Return True while another bounded focus transaction owns event ordering."""
    return bool(
        _alt_tab_state is not None
        or _deterministic_restore_state is not None
        or _window_focus_state is not None
        or _startup_speech_guard_active()
        or _modal_followup_watch_active()
        or _nvda_find_state is not None
        or _native_restore_passthrough_active()
        or _nvda_log_viewer_close_state is not None
        or _alt_f4_orphan_state is not None
        or (_quiet_until and time.monotonic() < _quiet_until)
    )


class _GUIThreadInfo(ctypes.Structure):
    """Win32 foreground input information for native dialogs and menus."""

    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


def _native_menu_handling_active(hwnd=None, obj=None):
    """Recognize foreground menu mode without requiring a focused menu item."""
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
        if not foreground or (hwnd is not None and int(hwnd or 0) != foreground):
            return False
        user32 = ctypes.windll.user32
        get_info = user32.GetGUIThreadInfo
        get_root = user32.GetAncestor
        is_window = user32.IsWindow
        get_owner = user32.GetWindow
        for function, argtypes, restype in (
            (get_info, [wintypes.DWORD, ctypes.POINTER(_GUIThreadInfo)], wintypes.BOOL),
            (get_root, [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            (is_window, [wintypes.HWND], wintypes.BOOL),
            (get_owner, [wintypes.HWND, wintypes.UINT], wintypes.HWND),
        ):
            try:
                function.argtypes = argtypes
                function.restype = restype
            except Exception:
                pass
        if not is_window(foreground):
            return False
        info = _GUIThreadInfo()
        info.cbSize = ctypes.sizeof(info)
        if get_info(0, ctypes.byref(info)) and int(info.flags or 0) & 0x1C:
            owner = int(info.hwndMenuOwner or 0)
            owner_root = int(get_root(owner, 2) or owner) if owner else 0
            if (owner and is_window(owner)
                    and (owner_root == foreground
                         or _window_owner_chain_contains(owner_root, foreground))
                    and int(winUser.getForegroundWindow() or 0) == foreground):
                return True

        # A menu-start event can expose its popup before accFocus points to an
        # item. Use the event/cached object itself, never an accessibility walk.
        if obj is None:
            obj = api.getFocusObject()
        root = int(_root_window_handle(obj) or 0)
        popup_class = _window_class_name(root)
        if popup_class not in {"#32768", "ttbpopupwindow", "ttbxpopupwindow"}:
            return False
        if _object_has_destroyed_window(obj) or getattr(obj, "role", None) not in {
            controlTypes.Role.POPUPMENU, controlTypes.Role.MENUITEM,
        }:
            return False
        owned = bool(
            root == foreground
            or _is_foreground_owned_native_popup_menu(obj, root, foreground)
            or _is_foreground_owned_custom_popup_menu(obj, root, foreground)
        )
        return owned and int(winUser.getForegroundWindow() or 0) == foreground
    except Exception:
        log.debugWarning("Native menu mode check failed", exc_info=True)
        return False


def _yield_native_menu_focus_speech(source):
    """Invalidate generic title/focus callbacks before native menu speech."""
    state = _window_focus_state
    if state is not None:
        _window_focus_finish(int(state.get("generation", 0) or 0), source)
    state = _alt_tab_state
    if state is not None:
        _finish_alt_tab_transaction(int(state.get("generation", 0) or 0), source)


def _is_foreground_owned_native_popup_menu(obj, root, foreground):
    """Return True for the active native menu owned by the foreground UI.

    Preserve native handling when Windows ties the live menu owner directly
    to the foreground, including hidden notification-icon owner windows.
    Apply the extra input/visibility checks only to an otherwise unowned
    hidden helper; that exception needs the foreground GUI thread and process.
    """
    info = None
    menu_owner = menu_owner_root = popup_thread = 0

    def reject(reason):
        log.debug(
            "Native popup ownership rejected: reason=%s foreground=%s "
            "popupRoot=%s popupThread=%s menuOwner=%s menuOwnerRoot=%s "
            "flags=%s active=%s focus=%s",
            reason, foreground, root, popup_thread, menu_owner, menu_owner_root,
            getattr(info, "flags", 0), getattr(info, "hwndActive", 0),
            getattr(info, "hwndFocus", 0),
        )
        return False

    try:
        root = int(root or 0)
        foreground = int(foreground or 0)
    except (TypeError, ValueError):
        return False
    if not root or not foreground or root == foreground:
        return False
    if _window_class_name(root) != "#32768":
        return False

    try:
        user32 = ctypes.windll.user32
        get_thread = user32.GetWindowThreadProcessId
        get_gui_thread_info = user32.GetGUIThreadInfo
        get_ancestor = user32.GetAncestor
        get_owner = user32.GetWindow
        is_window = user32.IsWindow
        is_visible = user32.IsWindowVisible
        for function, argtypes, restype in (
            (get_thread, [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            (get_gui_thread_info, [wintypes.DWORD, ctypes.POINTER(_GUIThreadInfo)], wintypes.BOOL),
            (get_ancestor, [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            (get_owner, [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            (is_window, [wintypes.HWND], wintypes.BOOL),
            (is_visible, [wintypes.HWND], wintypes.BOOL),
        ):
            try:
                function.argtypes = argtypes
                function.restype = restype
            except Exception:
                pass

        if not all(is_window(hwnd) for hwnd in (root, foreground)):
            return reject("popup or foreground is gone")
        popup_pid = wintypes.DWORD()
        popup_thread = int(get_thread(root, ctypes.byref(popup_pid)) or 0)
        if not popup_thread or not popup_pid.value:
            return reject("popup thread/process unavailable")

        info = _GUIThreadInfo()
        info.cbSize = ctypes.sizeof(info)
        if not get_gui_thread_info(popup_thread, ctypes.byref(info)):
            return reject("GUI thread information unavailable")
        menu_flags = 0x00000004 | 0x00000008 | 0x00000010
        if not int(info.flags or 0) & menu_flags:
            return reject("no active menu mode")

        menu_owner = int(info.hwndMenuOwner or 0)
        if not menu_owner or not is_window(menu_owner):
            return reject("menu owner is unavailable")
        menu_owner_root = int(get_ancestor(menu_owner, 2) or menu_owner)
        direct_owner = bool(
            menu_owner_root == foreground
            or _window_owner_chain_contains(menu_owner_root, foreground)
        )
        if direct_owner:
            # Tray programs can foreground their hidden owner while focus is
            # still null or moving from Explorer into the popup. Preserve the
            # original direct-owner rule: menu mode plus native ownership.
            if int(winUser.getForegroundWindow() or 0) != foreground:
                return reject("foreground changed during native menu validation")
            log.debug(
                "Treating directly owned native popup menu as foreground-owned: "
                "foreground=%s popupRoot=%s menuOwner=%s menuOwnerRoot=%s",
                foreground, root, menu_owner, menu_owner_root,
            )
            return True

        if not all(is_visible(hwnd) for hwnd in (root, foreground)):
            return reject("helper popup or foreground is hidden")
        foreground_pid = wintypes.DWORD()
        foreground_thread = int(get_thread(foreground, ctypes.byref(foreground_pid)) or 0)
        if (foreground_thread != popup_thread
                or foreground_pid.value != popup_pid.value):
            return reject("helper and foreground PID/thread do not match")
        active = int(info.hwndActive or 0)
        focus = int(info.hwndFocus or 0)
        if not active or int(get_ancestor(active, 2) or active) != foreground:
            return reject("helper menu has no active foreground form")
        focus_root = int(get_ancestor(focus, 2) or focus) if focus else 0
        if not focus or not is_window(focus) or focus_root not in (foreground, root):
            return reject("helper menu has no foreground/menu keyboard focus")

        # Some menu providers use an unowned hidden message/helper window.
        # Reject a helper chain that leads to a different visible form.
        owner = menu_owner_root
        chain = []
        for _ in range(8):
            if owner in (0, foreground):
                break
            owner_pid = wintypes.DWORD()
            if (owner in chain or not is_window(owner) or is_visible(owner)
                    or int(get_thread(owner, ctypes.byref(owner_pid)) or 0) != popup_thread
                    or owner_pid.value != popup_pid.value):
                return reject("menu helper belongs to another form/thread")
            chain.append(owner)
            owner = int(get_owner(owner, 4) or 0)
        else:
            return reject("menu helper owner chain exceeds limit")
        hidden_owner_chain = tuple(chain)
        owner_terminal = owner

        current = _GUIThreadInfo()
        current.cbSize = ctypes.sizeof(current)
        if (not get_gui_thread_info(popup_thread, ctypes.byref(current))
                or not int(current.flags or 0) & menu_flags
                or int(current.hwndMenuOwner or 0) != menu_owner
                or int(current.hwndActive or 0) != int(info.hwndActive or 0)
                or int(current.hwndFocus or 0) != int(info.hwndFocus or 0)):
            return reject("menu/input state changed during validation")
        if (int(winUser.getForegroundWindow() or 0) != foreground
                or _window_class_name(root) != "#32768"
                or not all(is_window(hwnd) and is_visible(hwnd) for hwnd in (root, foreground))):
            return reject("foreground or popup changed during validation")
        for hwnd in (root, menu_owner):
            current_pid = wintypes.DWORD()
            if (not is_window(hwnd)
                    or int(get_thread(hwnd, ctypes.byref(current_pid)) or 0) != popup_thread
                    or current_pid.value != popup_pid.value):
                return reject("popup or owner identity changed during validation")
        if int(get_ancestor(menu_owner, 2) or menu_owner) != menu_owner_root:
            return reject("menu owner root changed during validation")
        current_pid = wintypes.DWORD()
        if (int(get_thread(foreground, ctypes.byref(current_pid)) or 0) != popup_thread
                or current_pid.value != popup_pid.value):
            return reject("foreground identity changed during validation")
        for index, owner in enumerate(hidden_owner_chain):
            expected_owner = (hidden_owner_chain[index + 1]
                              if index + 1 < len(hidden_owner_chain) else owner_terminal)
            owner_pid = wintypes.DWORD()
            if (not is_window(owner) or is_visible(owner)
                    or int(get_thread(owner, ctypes.byref(owner_pid)) or 0) != popup_thread
                    or owner_pid.value != popup_pid.value
                    or int(get_owner(owner, 4) or 0) != expected_owner):
                return reject("menu helper changed during validation")
    except Exception:
        log.debugWarning("Native popup ownership validation failed", exc_info=True)
        return False

    log.debug(
        "Treating active native popup menu as foreground-owned: "
        "foreground=%s popupRoot=%s menuOwner=%s menuOwnerRoot=%s hiddenHelper=%s",
        foreground, root, menu_owner, menu_owner_root, not direct_owner,
    )
    return True


def _is_foreground_owned_custom_popup_menu(obj, root, foreground):
    """Validate a live TBX/Toolbar2000 popup without treating it as an app.

    Toolbar2000 assigns standalone popups to Application.Handle and captures
    the mouse to an AllocateHWnd utility window, leaving keyboard focus on the
    invoking form. v2 handled the capture helper but still rejected an owner
    whose WS_VISIBLE flag was set, including VCL's TApplication proxy.

    A same-thread TApplication owner is infrastructure, not another user form,
    whether IsWindowVisible reports true or false. A native owner ancestor of
    the foreground form is not a conflicting form either. These exceptions
    still require a live known menu, matching PID/thread, an active foreground
    form and verified keyboard focus. Unrelated visible forms remain rejected.
    Revalidate input, owner chains and HWND identities before returning. Never
    move focus, generate speech, or allow the helper/owner's own events here.
    """
    menu_classes = {"ttbpopupwindow", "ttbxpopupwindow"}
    popup_thread = foreground_thread = 0
    info = None
    hidden_capture = 0
    owner_checks = {}
    owner_detail = None
    application_owners = set()
    foreground_ancestor_owners = set()

    def reject(reason):
        # Only known custom-menu candidates reach these diagnostics. In
        # particular, do not query names/parents on unrelated stale providers.
        log.debug(
            "Custom popup ownership rejected: reason=%s foreground=%s "
            "popupRoot=%s popupThread=%s foregroundThread=%s "
            "active=%s focus=%s capture=%s captureClass=%r ownerDetail=%r",
            reason, foreground, root, popup_thread, foreground_thread,
            getattr(info, "hwndActive", 0), getattr(info, "hwndFocus", 0),
            getattr(info, "hwndCapture", 0),
            _window_class_name(int(getattr(info, "hwndCapture", 0) or 0)),
            owner_detail,
        )
        return False

    try:
        root = int(root or 0)
        foreground = int(foreground or 0)
        if not root or not foreground or root == foreground:
            return False
        if _window_class_name(root) not in menu_classes:
            return False
        if getattr(obj, "role", None) not in {
            controlTypes.Role.POPUPMENU, controlTypes.Role.MENUITEM,
        }:
            return reject("not a menu role")

        user32 = ctypes.windll.user32
        get_thread = user32.GetWindowThreadProcessId
        get_info = user32.GetGUIThreadInfo
        get_root = user32.GetAncestor
        get_owner = user32.GetWindow
        is_window = user32.IsWindow
        is_visible = user32.IsWindowVisible
        for function, argtypes, restype in (
            (get_thread, [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            (get_info, [wintypes.DWORD, ctypes.POINTER(_GUIThreadInfo)], wintypes.BOOL),
            (get_root, [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            (get_owner, [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            (is_window, [wintypes.HWND], wintypes.BOOL),
            (is_visible, [wintypes.HWND], wintypes.BOOL),
        ):
            try:
                function.argtypes = argtypes
                function.restype = restype
            except Exception:
                pass

        if not all(is_window(hwnd) and is_visible(hwnd) for hwnd in (root, foreground)):
            return reject("popup or foreground is gone/hidden")
        popup_pid = wintypes.DWORD()
        foreground_pid = wintypes.DWORD()
        popup_thread = int(get_thread(root, ctypes.byref(popup_pid)) or 0)
        foreground_thread = int(get_thread(foreground, ctypes.byref(foreground_pid)) or 0)
        if (not popup_thread or popup_thread != foreground_thread
                or not popup_pid.value or popup_pid.value != foreground_pid.value):
            return reject("popup and foreground PID/thread do not match")

        info = _GUIThreadInfo()
        info.cbSize = ctypes.sizeof(info)
        if not get_info(popup_thread, ctypes.byref(info)):
            return reject("GUI thread information unavailable")
        active = int(info.hwndActive or 0)
        if not active or int(get_root(active, 2) or active) != foreground:
            return reject("active form is not the foreground")

        def has_consistent_owner_chain(hwnd):
            nonlocal owner_detail
            # Inspect only native HWNDs. IsWindowVisible describes WS_VISIBLE;
            # it does not distinguish VCL's application proxy from a user form.
            # Toolbar2000 explicitly uses Application.Handle as ParentWindow.
            owner = hwnd
            seen = {hwnd}
            chain = []
            details = []
            for _ in range(8):
                owner = int(get_owner(owner, 4) or 0)  # GW_OWNER
                if not owner or owner == foreground:
                    chain.append((owner,))
                    signature = tuple(chain)
                    previous = owner_checks.get(hwnd)
                    if previous is not None and previous != signature:
                        owner_detail = (hwnd, "owner chain changed", previous, signature)
                        return False
                    owner_checks[hwnd] = signature
                    return True
                if owner in seen or not is_window(owner):
                    owner_detail = (hwnd, "owner cycle or destroyed owner", owner)
                    return False
                seen.add(owner)
                owner_pid = wintypes.DWORD()
                owner_thread = int(get_thread(owner, ctypes.byref(owner_pid)) or 0)
                owner_class = _window_class_name(owner)
                owner_visible = bool(is_visible(owner))
                details.append((owner, owner_class, owner_visible, owner_pid.value, owner_thread))
                owner_detail = (hwnd, tuple(details))
                # Even hidden owners must belong to this exact GUI thread/PID.
                if owner_thread != popup_thread or owner_pid.value != popup_pid.value:
                    return False
                chain.append((owner, owner_class, owner_pid.value, owner_thread))
                if owner_class == "tapplication":
                    application_owners.add(owner)
                elif owner_visible and owner_class not in menu_classes:
                    # A foreground modal form and its popup may both be owned
                    # by the same main form. Require a real ancestor link, not
                    # a matching process, title, or a shared arbitrary sibling.
                    if not _window_owner_chain_contains(foreground, owner):
                        return False
                    foreground_ancestor_owners.add(owner)
            owner_detail = (hwnd, "owner chain exceeds bound", tuple(details))
            return False

        if not has_consistent_owner_chain(root):
            return reject("popup has a conflicting owner")

        # Validate keyboard focus FIRST. Only capture is allowed to refer to
        # the hidden modal helper; it must not be the sole evidence of input.
        input_seen = False
        keyboard_focus_valid = False
        for kind, raw_hwnd in (("focus", info.hwndFocus), ("capture", info.hwndCapture)):
            hwnd = int(raw_hwnd or 0)
            if not hwnd:
                continue
            input_seen = True
            if not is_window(hwnd):
                return reject(kind + " window is destroyed")
            input_root = int(get_root(hwnd, 2) or hwnd)
            if input_root in {root, foreground}:
                if kind == "focus":
                    keyboard_focus_valid = True
                continue

            input_pid = wintypes.DWORD()
            if (int(get_thread(hwnd, ctypes.byref(input_pid)) or 0) != popup_thread
                    or input_pid.value != popup_pid.value):
                return reject(kind + " PID/thread do not match")

            if (_window_class_name(input_root) in menu_classes
                    and is_visible(input_root)
                    and has_consistent_owner_chain(input_root)):
                # Submenu navigation may keep input on the parent popup.
                if kind == "focus":
                    keyboard_focus_valid = True
                continue

            if (kind == "capture" and keyboard_focus_valid
                    and input_root == hwnd and not is_visible(hwnd)
                    and has_consistent_owner_chain(hwnd)):
                # Toolbar2000 TTBModalHandler.Create(0) captures to a live,
                # hidden AllocateHWnd utility window on this exact GUI thread.
                # Never promote/speak that helper or change Windows focus.
                hidden_capture = hwnd
                continue
            return reject(kind + " is neither foreground/menu input nor a valid capture helper")
        if not input_seen:
            return reject("no live input window")

        if (application_owners or foreground_ancestor_owners) and not keyboard_focus_valid:
            return reject("application/ancestor owner requires verified keyboard focus")

        # Live input evidence, not a cached same-process or class-name allow-list.
        # Recheck even when the menu captures directly (or capture is absent).
        current = _GUIThreadInfo()
        current.cbSize = ctypes.sizeof(current)
        if not get_info(popup_thread, ctypes.byref(current)):
            return reject("input recheck unavailable")
        current_active = int(current.hwndActive or 0)
        if (int(current.hwndCapture or 0) != int(info.hwndCapture or 0)
                or int(current.hwndFocus or 0) != int(info.hwndFocus or 0)
                or not current_active
                or int(get_root(current_active, 2) or current_active) != foreground):
            return reject("capture/focus changed during validation")
        if hidden_capture:
            if not is_window(hidden_capture) or is_visible(hidden_capture):
                return reject("capture helper is gone/visible")
            helper_pid = wintypes.DWORD()
            if (int(get_thread(hidden_capture, ctypes.byref(helper_pid)) or 0) != popup_thread
                    or helper_pid.value != popup_pid.value):
                return reject("capture helper identity changed")

        # Recheck HWND lifetime and identity so Alt+Tab/close/recycled handles
        # cannot turn this into a cached same-process exemption.
        if (int(winUser.getForegroundWindow() or 0) != foreground
                or not all(is_window(hwnd) and is_visible(hwnd) for hwnd in (root, foreground))):
            return reject("foreground or popup changed during validation")
        for hwnd in (root, foreground):
            current_pid = wintypes.DWORD()
            if (int(get_thread(hwnd, ctypes.byref(current_pid)) or 0) != popup_thread
                    or current_pid.value != popup_pid.value):
                return reject("popup or foreground identity changed")
        if _window_class_name(root) not in menu_classes:
            return reject("popup class changed during validation")
        # An owner may be destroyed/recycled or relinked during a native call.
        # Re-run each bounded chain; the saved signature also detects a switch
        # to a different (otherwise valid) application proxy in this one check.
        for checked_root in tuple(owner_checks):
            if not has_consistent_owner_chain(checked_root):
                return reject("owner chain changed during validation")
    except Exception:
        log.debugWarning("Custom popup ownership validation failed", exc_info=True)
        return False

    log.debug(
        "Treating active custom popup menu as foreground-owned: "
        "foreground=%s popupRoot=%s thread=%s focus=%s capture=%s "
        "captureClass=%r hiddenCapture=%s applicationOwners=%r foregroundAncestorOwners=%r",
        foreground, root, popup_thread, info.hwndFocus, info.hwndCapture,
        _window_class_name(int(info.hwndCapture or 0)), bool(hidden_capture),
        sorted(application_owners), sorted(foreground_ancestor_owners),
    )
    return True


def _is_owned_start_search_webview_surface(obj, root, foreground):
    """Return True for Start/Search WebView2 surfaces owned by the shell UI.

    Windows 11 Start/Search is split across processes.  The visible foreground
    window belongs to SearchHost.exe or StartMenuExperienceHost.exe, while its
    app-result context menu is exposed from an msedgewebview2.exe
    Chrome_WidgetWin_1 top level.  That WebView top level is not linked to the
    shell window through the Win32 GW_OWNER chain, so the generic background
    focus gate would otherwise mistake legitimate menu focus for chatter from
    another application.

    Keep this exception deliberately narrow: require the known shell host, a
    WebView2 Chrome top level, the Windows.UI.Core foreground class, and matching
    non-empty window captions.  Native NVDA can then present the menu item
    normally without arming the background-focus speech/repair guard.
    """
    try:
        root = int(root or 0)
        foreground = int(foreground or 0)
    except (TypeError, ValueError):
        return False
    if not root or not foreground or root == foreground:
        return False

    try:
        foreground_process = _window_process_name(foreground)
    except Exception:
        foreground_process = ""
    if foreground_process not in {
        "searchhost",
        "searchapp",
        "startmenuexperiencehost",
    }:
        return False

    try:
        foreground_class = _window_class_name(foreground)
    except Exception:
        foreground_class = ""
    if foreground_class != "windows.ui.core.corewindow":
        return False

    try:
        root_process = _window_process_name(root)
    except Exception:
        root_process = ""
    try:
        object_process = _appName(obj)
    except Exception:
        object_process = ""
    if root_process != "msedgewebview2" and object_process != "msedgewebview2":
        return False

    try:
        root_class = _window_class_name(root)
    except Exception:
        root_class = ""
    if root_class not in {"chrome_widgetwin_0", "chrome_widgetwin_1"}:
        return False

    try:
        foreground_title = " ".join((_window_text(foreground) or "").split()).casefold()
        root_title = " ".join((_window_text(root) or "").split()).casefold()
    except Exception:
        return False
    if not foreground_title or not root_title or foreground_title != root_title:
        return False

    log.debug(
        "Treating Start/Search WebView2 surface as foreground-owned: "
        "foreground=%s process=%r root=%s process=%r title=%r object=%s",
        foreground,
        foreground_process,
        root,
        root_process or object_process,
        root_title,
        _focus_object_summary(obj),
    )
    return True


def _is_unowned_dropbox_tray_status_update(event_name, obj, root, foreground):
    """Keep Dropbox's background sync status out of focus handoffs."""
    if event_name not in {"liveRegionChange", "nameChange", "valueChange"}:
        return False
    try:
        if (_window_text(root) or "").strip().casefold() != "dropbox tray":
            return False
        role = getattr(obj, "role", None)
        if getattr(role, "name", "") not in {"STATUSBAR", "PROGRESSBAR"}:
            return False
        return not (
            _window_owner_chain_contains(root, foreground)
            or _window_owner_chain_contains(foreground, root)
        )
    except Exception:
        return False


def _background_focus_event_is_unowned(obj, event_name=None):
    """Return (reject, root, foreground) for an event from another app.

    The real Win32 foreground HWND is authoritative.  An event from a
    different eligible top-level window is accepted only when it is an owned
    child of the foreground window or an explicit deterministic handoff is
    already managing the transition.  This is the condition seen when a busy
    background application emitted editor focus while Claude remained foreground.
    """
    try:
        root = int(_root_window_handle(obj) or 0)
    except Exception:
        root = 0
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0

    if (root and _window_class_name(root) == "#32770"
            and _active_standard_dialog_hwnd(foreground) == root):
        return False, root, foreground
    if _object_has_destroyed_window(obj):
        return True, root, foreground
    if not root or not foreground or root == foreground:
        return False, root, foreground

    # A delayed task-switcher event is obsolete once Windows has activated a
    # real window, including while a handoff still owns the speech sequence.
    # Apply this before the transaction exemption below.
    if ((_alt_tab_state is None or _alt_tab_state.get("alt_released"))
            and _alt_tab_is_switcher_hwnd(root)
            and not _alt_tab_is_switcher_hwnd(foreground)):
        return True, root, foreground

    if _explicit_focus_handoff_active_for_background_gate():
        # Focus transactions can allow temporary cross-window events. Dropbox
        # sync status is not focus speech, even during those transactions.
        if _is_unowned_dropbox_tray_status_update(event_name, obj, root, foreground):
            return True, root, foreground
        return False, root, foreground

    # An owned popup can report focus a few milliseconds before Windows updates
    # foreground.  Do not exempt a merely dialog-like background root here:
    # only an actual owner relationship makes the event foreground-owned.
    if _window_owner_chain_contains(root, foreground):
        return False, root, foreground

    # Native Win32 context menus are separate #32768 top-level windows and do
    # not become the foreground HWND.  Validate their live GUITHREADINFO menu
    # owner rather than treating the popup root itself as a background window.
    # _background_focus_event_is_unowned is also called by the final speech
    # boundary, so this one exception protects both event dispatch and the
    # resulting native NVDA menu-item announcement.
    if _is_foreground_owned_native_popup_menu(obj, root, foreground):
        return False, root, foreground

    # TBX/Toolbar2000 menus (including WinSCP Manage) use custom popup windows
    # without the native #32768 menu-owner state. Share the same decision at
    # dispatch and speech boundaries so native NVDA can announce their items.
    if _is_foreground_owned_custom_popup_menu(obj, root, foreground):
        return False, root, foreground

    # Windows 11 Start/Search context menus are rendered by a WebView2 process
    # whose top-level HWND is not in the foreground shell window's GW_OWNER
    # chain.  Treat that narrowly identified satellite as foreground-owned so
    # native NVDA can announce its focused list/menu items.
    if _is_owned_start_search_webview_surface(obj, root, foreground):
        return False, root, foreground

    # The real foreground HWND is sufficient after the explicit exceptions
    # above. Requiring the background root itself to pass the normal focus-target
    # eligibility test left a hole for wxWindowNR and transient console roots:
    # they could emit selection/name/editor events while Chromium remained the
    # foreground, yet their non-activatable root caused this gate to stand down.
    # Complete background silence requires those events to be rejected too.
    return True, root, foreground


# Terminal output is special: NVDA's LiveText behavior can turn a text-change
# event into speech later from a monitor thread.  Suppressing speech only at the
# synth boundary is therefore too late.  If a terminal is no longer foreground,
# stop its monitor and discard the output-bearing event itself.  A normal
# foreground gainFocus restarts monitoring with a fresh baseline.
_BACKGROUND_TERMINAL_CONTENT_EVENTS = frozenset({
    "textChange",
    "textInsert",
    "textRemove",
    "liveRegionChange",
    "UIA_notification",
    "UIA_systemAlert",
    "nameChange",
    "valueChange",
    "stateChange",
    "selection",
    "selectionAdd",
    "selectionRemove",
})


def _stop_unowned_terminal_monitor(obj, event_name):
    """Stop stale LiveText monitoring on a terminal that is not foreground."""
    stop_monitoring = getattr(obj, "stopMonitoring", None)
    if not callable(stop_monitoring):
        return False
    try:
        stop_monitoring()
        log.info(
            "Stopped background terminal LiveText monitor: event=%s object=%s",
            event_name,
            _focus_object_summary(obj),
        )
        return True
    except Exception:
        log.debugWarning(
            "Unable to stop background terminal LiveText monitor: event=%s object=%s",
            event_name,
            _focus_object_summary(obj),
            exc_info=True,
        )
        return False


def _execute_event_with_foreground_ownership(event_name, obj, **kwargs):
    """Reject every unowned background event before NVDA can speak it.

    NVDA's native executeEvent calls doPreGainFocus before the global-plugin
    event chain.  Filtering only in GlobalPlugin.event_gainFocus is therefore
    necessarily late: api.setFocusObject has already run.  This wrapper keeps
    the same foreground-ownership policy but applies it at the true dispatch
    boundary.
    """
    global _foreground_event_dispatch_depth
    global _foreground_event_dispatch_target
    _invalidate_dialog_role_cache(event_name, obj)
    original = _orig_execute_event
    if original is None:
        return None
    # These are cleanup notifications from api.setFocusObject. Their old root
    # is expected to be background or destroyed; suppressing them skips cleanup.
    if event_name in {"loseFocus", "focusExited"}:
        return original(event_name, obj, **kwargs)

    # The general background gate runs before native doPreGainFocus. Leave
    # active dialogs to NVDA at this earlier boundary as well. Inspect the
    # accessibility role only for focus events on the real foreground.
    if (
        _foreground_dialog_event_root(
            obj, allow_provider=event_name in {"foreground", "gainFocus", "focusEntered"},
        )
        and not _is_minitray_focus_bridge_object(obj)
    ):
        return original(event_name, obj, **kwargs)

    # The application and its own add-on handle their foreground controls.
    # Do not run this plugin's focus-cache/provider recovery alongside them.
    if _foreground_application_owns_focus_speech():
        return original(event_name, obj, **kwargs)

    try:
        if _object_has_destroyed_window(obj):
            return None
        if (
            event_name in {"foreground", "gainFocus", "focusEntered"}
            and _minitray_should_suppress_notification_area_focus(
                obj, "pre-dispatch " + str(event_name)
            )
        ):
            return None

        reject, root, foreground = _background_focus_event_is_unowned(obj, event_name)
        if reject:
            # LiveText/Windows Terminal output can outlive the event which woke
            # its monitor. Stop it for every rejected terminal event as a
            # defensive cleanup; ordinary objects simply skip this branch.
            if _is_terminal_object(obj):
                _stop_unowned_terminal_monitor(obj, event_name)

            # Do not limit ownership to gainFocus/focusEntered. Background
            # selection, state, name, value, caret, progress, live-region and
            # editor events can all independently construct speech. Once the
            # root is not owned by the real foreground, discard the event.
            log.info(
                "Suppressed unowned background event before NVDA dispatch: "
                "event=%s foreground=%s title=%r backgroundRoot=%s "
                "title=%r object=%s",
                event_name,
                foreground,
                _window_text(foreground),
                root,
                _window_text(root),
                _focus_object_summary(obj),
            )
            return None
    except Exception:
        # Never make the ownership layer a single point of failure.  If an
        # unusual provider object cannot be inspected, fall back to native NVDA.
        log.debugWarning(
            "Pre-dispatch background event ownership check failed: "
            "event=%s object=%s",
            event_name,
            _focus_object_summary(obj),
            exc_info=True,
        )

    previous_target = _foreground_event_dispatch_target
    try:
        dispatch_root = int(_root_window_handle(obj) or 0)
        foreground_dispatch = bool(
            event_name in {"foreground", "gainFocus", "focusEntered"}
            and dispatch_root and not _object_has_destroyed_window(obj)
            and dispatch_root == int(winUser.getForegroundWindow() or 0)
        )
    except Exception:
        foreground_dispatch = False
    if foreground_dispatch:
        _foreground_event_dispatch_depth += 1
        _foreground_event_dispatch_target = (dispatch_root, _window_process_id(dispatch_root))
    try:
        return original(event_name, obj, **kwargs)
    finally:
        if foreground_dispatch:
            _foreground_event_dispatch_depth -= 1
            _foreground_event_dispatch_target = previous_target
            if not _foreground_event_dispatch_depth:
                _synchronize_nvda_foreground_cache("post-dispatch " + str(event_name))


def _install_background_event_ownership_hook():
    global _orig_execute_event
    global _background_focus_watch_active, _background_focus_watch_generation
    if _orig_execute_event is not None:
        return
    _orig_execute_event = eventHandler.executeEvent
    eventHandler.executeEvent = _execute_event_with_foreground_ownership
    _background_focus_watch_active = True
    _background_focus_watch_generation += 1
    core.callLater(200, _watch_destroyed_focus, _background_focus_watch_generation)
    log.info(
        "Installed pre-dispatch background event ownership hook: "
        "all unowned background events are discarded before NVDA dispatch"
    )


def _remove_background_event_ownership_hook():
    global _orig_execute_event
    global _background_focus_watch_active, _background_focus_watch_generation
    global _background_focus_repair_generation
    global _foreground_cache_repair_state
    _background_focus_watch_active = False
    _background_focus_watch_generation += 1
    _background_focus_repair_generation += 1
    _foreground_cache_repair_state = None
    _clear_background_focus_repair()
    original = _orig_execute_event
    if original is None:
        return
    try:
        if eventHandler.executeEvent is _execute_event_with_foreground_ownership:
            eventHandler.executeEvent = original
    finally:
        _orig_execute_event = None


def _repair_nvda_focus_after_background_event(generation, foreground, rejected_root):
    """Recover through native gainFocus, including normal foreground speech.

    Never reactivate a window, replay old speech, or resurrect a cached object.
    The target HWND/PID and current focus are checked again after provider work.
    """
    state = _background_focus_repair_state
    if (not _background_focus_watch_active or state is None
            or state["generation"] != generation or state.get("finished")):
        return

    def target_is_current():
        return bool(
            _background_focus_repair_state is state
            and _background_focus_watch_active
            and getPhysicalInputStamp() == state["input"]
            and int(winUser.getForegroundWindow() or 0) == foreground
            and int(_window_process_id(foreground) or 0) == state["pid"]
            and ctypes.windll.user32.IsWindow(foreground)
            and not _foreground_application_owns_focus_speech(foreground)
        )

    try:
        if not target_is_current():
            if _background_focus_repair_state is state:
                _clear_background_focus_repair()
            return
        current = api.getFocusObject()
        # A native event or a user gesture won the race. Do not replay it.
        if (current is not state["focus"]
                or (not _object_has_destroyed_window(current)
                    and not _background_focus_event_is_unowned(current)[0])):
            _clear_background_focus_repair()
            return
        state["attempts"] += 1
        # Give already queued native focus precedence over synthesized recovery.
        if not eventHandler.isPendingEvents("gainFocus"):
            desktop = api.getDesktopObject()
            candidate = desktop.objectWithFocus() if desktop is not None else None
            if (target_is_current() and api.getFocusObject() is current
                    and candidate is not None and candidate is not current
                    and not _object_has_destroyed_window(candidate)
                    and int(_root_window_handle(candidate) or 0) == foreground):
                log.info(
                    "Recovering NVDA focus after stale/destroyed window: "
                    "foreground=%s pid=%s rejectedRoot=%s source=%s attempt=%s",
                    foreground, state["pid"], rejected_root,
                    state["source"], state["attempts"],
                )
                # doPreGainFocus updates both the focus and foreground caches,
                # runs loseFocus/focusExited cleanup, and announces via NVDA.
                # Do not setFocusObject silently and lose the new announcement.
                eventHandler.executeEvent("gainFocus", candidate)
                if (target_is_current()
                        and not _object_has_destroyed_window(api.getFocusObject())
                        and int(_root_window_handle(api.getFocusObject()) or 0) == foreground):
                    _clear_background_focus_repair()
                    return
    except Exception:
        log.debugWarning("Foreground focus recovery attempt failed", exc_info=True)

    if _background_focus_repair_state is not state:
        return
    if time.monotonic() >= state["deadline"] or state["attempts"] >= 10:
        state["finished"] = True
        log.info(
            "Foreground focus recovery exhausted: foreground=%s rejectedRoot=%s attempts=%s",
            foreground, rejected_root, state["attempts"],
        )
        return
    core.callLater(100, _repair_nvda_focus_after_background_event,
                   generation, foreground, rejected_root)


def _reject_unowned_background_focus_event(obj, event_name):
    """Drop background events without scheduling work in the active application."""
    reject, root, foreground = _background_focus_event_is_unowned(obj)
    if not reject:
        return False
    # HWND diagnostics remain safe even after the object's provider has exited.
    log.info("Suppressed unowned background %s: foreground=%s backgroundRoot=%s",
             event_name, foreground, root)
    return True


def _background_focus_speech_guard_should_suppress(sequence):
    """Drop speech while NVDA's cached focus belongs to a background root."""
    global _background_focus_guard_until
    global _background_focus_rejected_root
    global _background_focus_expected_foreground

    # Foreground events may speak a new title before cached focus catches up.
    # Their ownership has already been validated at the dispatch boundary.
    if _foreground_event_dispatch_depth:
        try:
            target, pid = _foreground_event_dispatch_target
            if (target and int(winUser.getForegroundWindow() or 0) == target
                    and _window_process_id(target) == pid):
                return False
        except Exception:
            pass
    # Scheduling is safe at the speech boundary; provider work happens later.
    # Do not replay this sequence: it may describe the now-destroyed application row.
    _request_background_focus_repair("speech")

    # This confirmation is an NVDA-global command rather than application-owned
    # content. Preserve it even if a stale focus cache is being repaired.
    try:
        if " ".join(_plain_strings(sequence)).strip().casefold() == "plugins reloaded":
            return False
    except Exception:
        pass

    now = time.monotonic()
    guard_active = bool(
        _background_focus_guard_until
        and now < float(_background_focus_guard_until)
    )
    if _background_focus_guard_until and not guard_active:
        _background_focus_guard_until = 0.0
        _background_focus_rejected_root = 0
        _background_focus_expected_foreground = 0
    try:
        foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground = 0
    try:
        focus = api.getFocusObject()
        focus_root = int(_root_window_handle(focus) or 0) if focus is not None else 0
    except Exception:
        focus = None
        focus_root = 0

    # Independent final boundary: an event/provider may have mutated NVDA's
    # logical focus without passing through the guarded focus-event path. The
    # Win32 foreground remains authoritative, so never synthesize speech while
    # cached focus belongs to an unowned top-level window.
    try:
        reject, rejected_root, actual_foreground = (
            _background_focus_event_is_unowned(focus)
        )
        ownership_checked = True
    except Exception:
        reject = False
        rejected_root = 0
        actual_foreground = foreground
        ownership_checked = False
    if (
        guard_active
        and foreground == int(_background_focus_expected_foreground or 0)
        and focus_root == int(_background_focus_rejected_root or 0)
    ):
        # Menu mode/ownership can settle after an initial rejected event. A
        # stale guard must not silence a now-valid popup for another 1.5 s or
        # let its pending recovery timer pull focus back to the invoking tree.
        if ownership_checked and not reject:
            _clear_background_focus_repair()
            return False
        log.info(
            "Suppressed trailing speech owned by rejected background focus: "
            "foreground=%s backgroundRoot=%s speech=%r",
            foreground,
            _background_focus_rejected_root,
            _plain_strings(sequence),
        )
        return True
    if reject:
        log.info(
            "Suppressed speech while NVDA focus belonged to a background "
            "window: foreground=%s backgroundRoot=%s speech=%r",
            actual_foreground,
            rejected_root,
            _plain_strings(sequence),
        )
        return True
    return False


def _estimate_minitray_speech_ms(sequence):
    """Conservative callback-free duration estimate for one speech sequence."""
    text = " ".join(_plain_strings(sequence))
    if not text:
        return MINITRAY_QUEUE_MIN_SPEECH_MS
    words = len(text.split())
    punctuation = sum(text.count(ch) for ch in ".,;:!?")
    estimate = max(
        words * MINITRAY_QUEUE_WORD_MS,
        len(text) * MINITRAY_QUEUE_CHAR_MS,
    )
    estimate += punctuation * MINITRAY_QUEUE_PUNCT_MS + 450
    return max(
        MINITRAY_QUEUE_MIN_SPEECH_MS,
        min(estimate, MINITRAY_QUEUE_MAX_SPEECH_MS),
    )


def _extend_quiet_for_minitray(milliseconds):
    global _quiet_until
    if milliseconds <= 0:
        return
    _quiet_until = max(
        _quiet_until,
        time.monotonic() + milliseconds / 1000.0,
    )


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


def _is_single_hide_gesture(gesture):
    """True only for MiniTray's single-window Shift+Escape command."""
    return _normalized_gesture_keys(gesture) == frozenset({"shift", "escape"})


def _is_minitray_command_gesture(gesture):
    keys = _normalized_gesture_keys(gesture)
    return keys in {
        frozenset({"shift", "escape"}),
        frozenset({"control", "l"}),
        frozenset({"control", "shift", "l"}),
        frozenset({"alt", "shift", "escape"}),
        frozenset({"control", "alt", "m"}),
        frozenset({"control", "alt", "h"}),
        frozenset({"control", "alt", "4"}),
        frozenset({"control", "alt", "5"}),
        frozenset({"control", "alt", "z"}),
        frozenset({"control", "alt", "shift", "q"}),
    }


def _supersede_minitray_hide_for_shift_escape():
    """Let a new Shift+Escape replace stale MiniTray hide speech immediately.

    Only hide/hide_focus results are superseded. Restore results and unrelated
    MiniTray messages are left intact. The next hide result is inserted at the
    front of the pending queue so it corresponds to the window state the user
    just requested.
    """
    global _minitray_announcement_generation
    global _minitray_announcement_active
    global _minitray_announcement_scheduled
    global _minitray_current_announcement
    global _minitray_prioritize_next_hide

    hide_kinds = {"hide", "hide_focus"}
    superseded = False

    current = _minitray_current_announcement
    if (
        _minitray_announcement_active
        and current is not None
        and current.get("kind") in hide_kinds
    ):
        superseded = True
        # Invalidate the old completion callback before cancelling the synth.
        _minitray_announcement_generation += 1
        _minitray_announcement_active = False
        _minitray_announcement_scheduled = False
        _minitray_current_announcement = None
        if current.get("kind") == "hide_focus":
            _drop_restore_transaction(
                current.get("restore_token", 0),
                "superseded by new Shift+Escape",
            )
        try:
            if _orig_cancel_speech is not None:
                _orig_cancel_speech()
            else:
                speech.cancelSpeech()
        except Exception:
            log.debugWarning(
                "Unable to cancel superseded MiniTray hide speech",
                exc_info=True,
            )
        log.info(
            "Superseded active MiniTray hide announcement for Shift+Escape: "
            "kind=%s text=%r",
            current.get("kind"),
            current.get("spoken_text"),
        )

    # Pending hide results describe older window states after another explicit
    # Shift+Escape, so discard only those. Keep restore/final/menu results.
    kept = []
    removed_pending = 0
    for pending in _minitray_announcement_queue:
        if pending.get("kind") in hide_kinds:
            removed_pending += 1
            superseded = True
            if pending.get("kind") == "hide_focus":
                _drop_restore_transaction(
                    pending.get("restore_token", 0),
                    "pending hide superseded by new Shift+Escape",
                )
        else:
            kept.append(pending)
    if removed_pending:
        _minitray_announcement_queue[:] = kept
        log.info(
            "Discarded %s pending MiniTray hide announcement(s) for new Shift+Escape",
            removed_pending,
        )

    # The AHK result arrives a few milliseconds after the keyboard gesture.
    # Prioritize that next hide ahead of any unrelated pending MiniTray status.
    _minitray_prioritize_next_hide = True
    return superseded


def _cancel_minitray_speech_for_user_input(reason="user input"):
    """Release only MiniTray-owned speech/quiet state for ordinary user input."""
    global _quiet_until
    global _menu_announcement_serial
    global _hide_announcement_serial
    global _restore_final_announcement_serial
    global _minitray_announcement_generation
    global _minitray_announcement_active
    global _minitray_announcement_scheduled
    global _minitray_current_announcement
    global _minitray_menu_waiting_for_navigation
    global _minitray_menu_initial_speech_pending
    global _minitray_compact_menu_until

    reason_norm = str(reason or "").casefold().replace(" ", "")
    navigation_reason = any(
        token in reason_norm
        for token in (
            "downarrow", "uparrow", "leftarrow", "rightarrow",
            "home", "end", "pageup", "pagedown", "popupnavigation",
        )
    )
    menu_waiting = bool(_minitray_menu_waiting_for_navigation)

    if not _minitray_queue_busy() and not _quiet_until and not menu_waiting:
        return False

    # If the user explicitly navigates before the menu label finishes, MTNAV
    # will release the opening hold immediately before AHK changes selection.
    # Any other user action abandons the staged first-item announcement.
    if menu_waiting and not navigation_reason:
        _minitray_menu_waiting_for_navigation = False
        _minitray_menu_initial_speech_pending = None
        _minitray_compact_menu_until = 0.0

    _quiet_until = 0.0
    _menu_announcement_serial += 1
    _hide_announcement_serial += 1
    _restore_final_announcement_serial += 1
    _minitray_announcement_generation += 1
    _minitray_announcement_queue.clear()
    _minitray_announcement_active = False
    _minitray_announcement_scheduled = False
    _minitray_current_announcement = None
    _cancel_all_restore_transactions(
        "MiniTray queue released for " + reason
    )

    if _orig_cancel_speech is not None:
        try:
            _orig_cancel_speech()
        except Exception:
            log.debugWarning(
                "Unable to cancel MiniTray speech for user input",
                exc_info=True,
            )
    log.info("Released MiniTray speech suppression for %s", reason)
    return True




def _stop_active_say_all(reason):
    """Stop browser page-load Say All without cancelling protected title speech."""
    try:
        if speechSayAll.SayAllHandler.isRunning():
            speechSayAll.SayAllHandler.stop()
            log.info("Stopped Say All for %s", reason)
    except Exception:
        log.debugWarning("Unable to stop Say All for %s", reason, exc_info=True)


def _acquire_virtual_buffer_guard(token, keys):
    """Reference-count temporary virtual-buffer settings forced to False."""
    global _browser_restore_saved_vb_config

    if token in _browser_restore_guard_tokens:
        return True

    requested = tuple(dict.fromkeys(keys or ()))
    if not requested:
        return False

    acquired = []
    try:
        vb = config.conf["virtualBuffers"]
        for key in requested:
            count = int(_browser_restore_vb_refcounts.get(key, 0) or 0)
            if count == 0:
                _browser_restore_saved_vb_config[key] = bool(vb[key])
            _browser_restore_vb_refcounts[key] = count + 1
            vb[key] = False
            acquired.append(key)
        _browser_restore_guard_tokens[token] = tuple(acquired)
        return True
    except Exception:
        # Roll back only the keys acquired by this token. Existing overlapping
        # guards must remain intact.
        try:
            vb = config.conf["virtualBuffers"]
            for key in reversed(acquired):
                count = int(_browser_restore_vb_refcounts.get(key, 0) or 0) - 1
                if count <= 0:
                    _browser_restore_vb_refcounts.pop(key, None)
                    if key in _browser_restore_saved_vb_config:
                        vb[key] = _browser_restore_saved_vb_config.pop(key)
                else:
                    _browser_restore_vb_refcounts[key] = count
        except Exception:
            pass
        log.exception("Unable to arm MiniTray virtual-buffer guard")
        return False


def _release_virtual_buffer_guard(token):
    """Release one reference-counted virtual-buffer guard token."""
    keys = _browser_restore_guard_tokens.pop(token, None)
    if not keys:
        return {}

    restored = {}
    try:
        vb = config.conf["virtualBuffers"]
        for key in keys:
            count = int(_browser_restore_vb_refcounts.get(key, 0) or 0) - 1
            if count <= 0:
                _browser_restore_vb_refcounts.pop(key, None)
                if key in _browser_restore_saved_vb_config:
                    value = _browser_restore_saved_vb_config.pop(key)
                    vb[key] = value
                    restored[key] = value
            else:
                _browser_restore_vb_refcounts[key] = count
        return restored
    except Exception:
        log.exception("Unable to release MiniTray virtual-buffer guard")
        return restored


def _activate_browser_restore_guard(token, target_hwnd):
    """Temporarily disable browser page-load reading and automatic mode changes."""
    app_name = _window_process_name(target_hwnd)
    if app_name not in BROWSER_RESTORE_APPS:
        return False

    token = int(token or 0)
    if not token:
        return False

    if not _acquire_virtual_buffer_guard(token, BROWSER_RESTORE_VB_KEYS):
        return False

    _stop_active_say_all("browser restore transaction")
    log.info(
        "Browser restore guard armed: token=%s hwnd=%s app=%s "
        "autoSayAll=False autoFocusMode=False autoCaretMode=False",
        token,
        target_hwnd,
        app_name,
    )
    return True


def _release_browser_restore_guard(token, reason):
    """Release one browser restore guard and restore unshared user settings."""
    token = int(token or 0)
    if token not in _browser_restore_guard_tokens:
        return
    restored = _release_virtual_buffer_guard(token)
    log.info(
        "Browser restore guard released: token=%s reason=%s restored=%s",
        token,
        reason,
        restored,
    )


def _arm_minitray_mode_guard(token, timeout_ms):
    """Freeze browser auto-mode/Say-All behavior before a hide moves focus."""
    token = ("minitray-mode", int(token or 0))
    timeout_ms = max(100, min(int(timeout_ms or 0), 5000))
    if not token[1]:
        return False

    # A hide is an explicit navigation action, so any Say All already owned by
    # the window being left should stop before Windows moves focus.  More
    # importantly, autoSayAllOnPageLoad is held False *before* the revealed
    # browser can build its new virtual buffer; v2 only disabled auto focus-mode
    # switching, allowing a short page-load Say All burst that was then cut off.
    _stop_active_say_all("MiniTray pre-hide guard")
    if not _acquire_virtual_buffer_guard(token, MINITRAY_MODE_GUARD_VB_KEYS):
        return False
    core.callLater(timeout_ms, _release_minitray_mode_guard, token[1], "timeout")
    log.info(
        "MiniTray mode-change guard armed: token=%s timeoutMs=%s "
        "autoSayAll=False autoFocusMode=False autoCaretMode=False",
        token[1],
        timeout_ms,
    )
    return True


def _release_minitray_mode_guard(token, reason="explicit release"):
    key = ("minitray-mode", int(token or 0))
    if key not in _browser_restore_guard_tokens:
        return
    restored = _release_virtual_buffer_guard(key)
    log.info(
        "MiniTray mode-change guard released: token=%s reason=%s restored=%s",
        key[1],
        reason,
        restored,
    )


def _release_all_browser_restore_guards(reason):
    """Emergency cleanup used on plugin unload/reload."""
    # Restore each original value exactly once, regardless of overlapping guards.
    saved = dict(_browser_restore_saved_vb_config)
    _browser_restore_guard_tokens.clear()
    _browser_restore_vb_refcounts.clear()
    _browser_restore_saved_vb_config.clear()
    if not saved:
        return
    try:
        vb = config.conf["virtualBuffers"]
        for key, value in saved.items():
            vb[key] = value
        log.info("Browser/transition guards cleared: reason=%s restored=%s", reason, saved)
    except Exception:
        log.exception("Unable to clear browser/transition guards")


def _parse_mode_guard(text):
    """Parse MTMODEGUARD:<token>:<timeoutMs>, where timeout 0 releases."""
    if not text or not text.startswith(MODE_GUARD_PREFIX):
        return None
    payload = text[len(MODE_GUARD_PREFIX):]
    if payload.endswith(CLOSE_CHAR):
        payload = payload[:-1]
    try:
        token_text, timeout_text = payload.split(":", 1)
        return int(token_text), max(0, min(int(timeout_text), 5000))
    except (TypeError, ValueError):
        return None




def _capture_minitray_quiet_terminal_focus(sequence):
    """Remember native terminal focus speech swallowed by MTQUIET.

    During a single-window hide, Windows focuses the newly exposed console
    before MiniTray has sent MTHIDEFOCUS.  MTQUIET correctly prevents that
    native event from speaking, but for some legacy consoles the event is also the
    only reliable source of the actual prompt (for example
    ``terminal, PS D:\\Git\\project>``).  Keep only that very narrow shape,
    keyed by the terminal root HWND, so the subsequent explicit hide-focus
    transaction can consume it.
    """
    strings = [
        item.strip()
        for item in _plain_strings(sequence or [])
        if isinstance(item, str) and item.strip()
    ]
    if len(strings) < 2 or strings[0].casefold() != "terminal":
        return False

    try:
        obj = api.getFocusObject()
    except Exception:
        obj = None
    if obj is None or not _is_terminal_object(obj):
        return False

    hwnd = int(_root_window_handle(obj) or 0)
    if not hwnd:
        return False

    payload = [
        item for item in strings[1:]
        if item.casefold() not in {"terminal", "window"}
    ]
    if not payload:
        return False

    frozen = _freeze_focus_speech_sequence(list(sequence or []))
    if not frozen or not _focus_sequence_is_meaningful(frozen):
        return False

    _minitray_quiet_terminal_focus_by_window[hwnd] = {
        "sequence": list(frozen),
        "obj": obj,
        "time": time.monotonic(),
        "summary": _focus_object_summary(obj),
    }
    # Keep this a tiny one-shot cache.  Stale entries are worse than a
    # title-only fallback, so discard anything older than a few seconds and
    # cap the map aggressively.
    cutoff = time.monotonic() - 3.0
    for cached_hwnd, entry in list(_minitray_quiet_terminal_focus_by_window.items()):
        if float(entry.get("time", 0.0) or 0.0) < cutoff:
            _minitray_quiet_terminal_focus_by_window.pop(cached_hwnd, None)
    while len(_minitray_quiet_terminal_focus_by_window) > 8:
        oldest = min(
            _minitray_quiet_terminal_focus_by_window,
            key=lambda key: _minitray_quiet_terminal_focus_by_window[key].get("time", 0.0),
        )
        _minitray_quiet_terminal_focus_by_window.pop(oldest, None)

    log.info(
        "Captured terminal focus speech inside MiniTray quiet window: "
        "hwnd=%s speech=%r",
        hwnd,
        strings,
    )
    return True


def _consume_minitray_quiet_terminal_focus(target_hwnd):
    """Return a fresh terminal focus sequence captured before MTHIDEFOCUS."""
    target_hwnd = int(target_hwnd or 0)
    entry = _minitray_quiet_terminal_focus_by_window.pop(target_hwnd, None)
    if not entry:
        return None
    if (time.monotonic() - float(entry.get("time", 0.0) or 0.0)) > 3.0:
        return None
    return entry


def _restore_focus_signature(obj):
    """Return a stable logical identity for a restored focus object."""
    if obj is None:
        return None
    try:
        role = getattr(obj, "role", None)
        role_name = getattr(role, "name", str(role))
    except Exception:
        role_name = "?"
    try:
        hwnd = int(getattr(obj, "windowHandle", 0) or 0)
    except Exception:
        hwnd = 0
    try:
        class_name = (getattr(obj, "windowClassName", "") or "").casefold()
    except Exception:
        class_name = ""
    try:
        name = (getattr(obj, "name", "") or "").strip()
    except Exception:
        name = ""
    try:
        automation_id = (getattr(obj, "UIAAutomationId", "") or "").strip()
    except Exception:
        automation_id = ""
    return (
        _root_window_handle(obj),
        hwnd,
        role_name,
        class_name,
        automation_id,
        name,
    )


def _restore_transaction_for_hwnd(hwnd):
    hwnd = int(hwnd or 0)
    if not hwnd:
        return None
    matches = [
        state
        for state in _restore_transactions.values()
        if (
            state.get("target_hwnd") == hwnd
            and state.get("phase") in {"settling", "ready", "announcing"}
        )
    ]
    if not matches:
        return None
    return max(matches, key=lambda state: state.get("token", 0))


def _begin_restore_transaction(target_hwnd, target_pid, spoken_text):
    """Create an explicit MiniTray hide/restore focus transaction."""
    global _restore_transaction_serial

    target_hwnd = int(target_hwnd or 0)
    target_pid = int(target_pid or 0)
    _restore_transaction_serial += 1
    token = _restore_transaction_serial
    now = time.monotonic()

    target_app = _window_process_name(target_hwnd)
    _restore_transactions[token] = {
        "token": token,
        "target_hwnd": target_hwnd,
        "target_pid": target_pid,
        "target_app": target_app,
        "spoken_text": spoken_text,
        "phase": "settling",
        "started_at": now,
        # Start the stabilization deadline when this queued restore actually
        # gets sampled, not when it is first enqueued. A long title/focus
        # announcement ahead of it must not consume its entire settle budget.
        "sample_started_at": 0.0,
        "deadline": 0.0,
        "last_signature": None,
        "stable_samples": 0,
        "last_focus_summary": "",
        "suppressed_speech": 0,
        "suppressed_cancel": 0,
        "ready_reason": "",
        "captured_focus_score": -10000,
        "captured_focus_sequence": [],
        "captured_focus_signature": None,
        "captured_focus_source": "",
        "captured_focus_summary": "",
        "captured_context_included": False,
        "appmodule_focus_normalizer_active": False,
        "appmodule_focus_module": None,
        "appmodule_focus_token": 0,
    }

    _activate_browser_restore_guard(token, target_hwnd)

    # Console/terminal focus speech can be generated while MTQUIET is
    # still suppressing ordinary speech, before MTHIDEFOCUS identifies the
    # exposed HWND.  Consume that terminal-only one-shot capture first.
    quiet_terminal = _consume_minitray_quiet_terminal_focus(target_hwnd)
    if quiet_terminal:
        terminal_obj = quiet_terminal.get("obj")
        terminal_sequence = quiet_terminal.get("sequence", [])
        if _capture_restore_transaction_focus_from_sequence(
            _restore_transactions[token],
            terminal_obj,
            terminal_sequence,
            "MiniTray quiet-window native terminal focus speech",
        ):
            log.info(
                "Seeded MiniTray focus transaction from quiet-window terminal speech: "
                "token=%s hwnd=%s focus=%s speech=%r",
                token,
                target_hwnd,
                _restore_transactions[token].get("captured_focus_summary", ""),
                _plain_strings(_restore_transactions[token].get("captured_focus_sequence", [])),
            )

    log.info(
        "MiniTray restore transaction armed: token=%s hwnd=%s pid=%s text=%r",
        token,
        target_hwnd,
        target_pid,
        spoken_text,
    )
    return token


def _drop_restore_transaction(token, reason):
    state = _restore_transactions.pop(int(token or 0), None)
    if state is None:
        _release_browser_restore_guard(token, reason)
        return
    _release_browser_restore_guard(token, reason)
    log.info(
        "MiniTray restore transaction ended: token=%s hwnd=%s phase=%s "
        "reason=%s suppressedSpeech=%s suppressedCancel=%s",
        state.get("token"),
        state.get("target_hwnd"),
        state.get("phase"),
        reason,
        state.get("suppressed_speech", 0),
        state.get("suppressed_cancel", 0),
    )


def _cancel_all_restore_transactions(reason):
    for token in list(_restore_transactions):
        _drop_restore_transaction(token, reason)


def _restore_transaction_sample(item):
    """Capture a meaningful focus without ever lengthening title->focus speech.

    At 150 ms, use the control immediately if it is meaningful. If the provider
    has exposed only a blank/UNKNOWN proxy (or nothing), listen briefly longer
    before the title starts. This extra acquisition time is *before* speech;
    once speech starts, title -> focus remains the fixed 80 ms BreakCommand.
    """
    token = int(item.get("restore_token", 0) or 0)
    state = _restore_transactions.get(token)
    if state is None:
        token = _begin_restore_transaction(
            item.get("target_hwnd", 0),
            item.get("target_pid", 0),
            item.get("spoken_text", ""),
        )
        item["restore_token"] = token
        state = _restore_transactions[token]

    now = time.monotonic()
    started_at = float(state.get("started_at", now) or now)
    elapsed_ms = max(0, int((now - started_at) * 1000.0))

    # Single-window hide already performs its foreground handoff while MTQUIET
    # is active, so by the time MTHIDEFOCUS arrives the new focus is usually
    # already real.  Do not impose the restore path's full 150 ms settle on it.
    # If native focus speech was captured before the handoff (notably terminals),
    # it is already frozen and target-HWND matched, so it can be used immediately.
    if item.get("kind") == "hide_focus" and state.get("captured_focus_sequence"):
        state["phase"] = "ready"
        state["ready_reason"] = "pre-handoff focus already captured at %sms" % elapsed_ms
        return True, state["ready_reason"]

    settle_ms = (
        HIDE_FOCUS_CAPTURE_SETTLE_MS
        if item.get("kind") == "hide_focus"
        else RESTORE_FOCUS_CAPTURE_SETTLE_MS
    )
    if elapsed_ms < settle_ms:
        remaining_ms = settle_ms - elapsed_ms
        item["restore_wait_ms"] = remaining_ms
        return False, "initial focus settle (%sms remaining)" % remaining_ms

    captured = _capture_restore_focus_snapshot(item, "pre-title")
    if captured:
        state["phase"] = "ready"
        state["ready_reason"] = "meaningful focus captured at %sms" % elapsed_ms
        return True, state["ready_reason"]

    if elapsed_ms < RESTORE_FOCUS_CAPTURE_HARD_MS:
        remaining_ms = RESTORE_FOCUS_CAPTURE_HARD_MS - elapsed_ms
        item["restore_wait_ms"] = min(
            RESTORE_FOCUS_CAPTURE_RETRY_MS,
            max(1, remaining_ms),
        )
        return False, "waiting for meaningful focus (%sms remaining)" % remaining_ms

    # Hard deadline: never substitute a blank UNKNOWN/provider proxy. A
    # title-only result is preferable to announcing accessibility plumbing.
    state["phase"] = "ready"
    state["ready_reason"] = "focus unavailable at %sms hard deadline" % elapsed_ms
    return True, state["ready_reason"]


def _handle_restore_transaction_speech(sequence, args, kwargs):
    """Discard native speech while an explicit MiniTray restore owns foreground."""
    try:
        foreground_hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground_hwnd = 0

    state = _restore_transaction_for_hwnd(foreground_hwnd)
    if state is None:
        return False, None

    if state.get("appmodule_focus_normalizer_active"):
        state["suppressed_speech"] = state.get("suppressed_speech", 0) + 1
        log.info(
            "Discarded native speech while appModule resolves MiniTray focus: "
            "token=%s hwnd=%s speech=%r",
            state.get("token"), foreground_hwnd, _plain_strings(sequence),
        )
        return True, None

    # Harvest the already-focused object while discarding its native chatter.
    # This turns native focus events into data for our single deterministic
    # title+focus utterance without allowing them to speak independently.
    try:
        focus_obj = api.getFocusObject()

        # Terminal providers are the important exception to object-first capture.
        # Their object can transiently report only the window caption while the
        # native focus speech already contains the real prompt. Prefer the native
        # terminal sequence first; all other controls retain the proven object-
        # first behavior.
        captured_from_native = False
        if focus_obj is not None and _is_terminal_object(focus_obj):
            captured_from_native = _capture_restore_transaction_focus_from_sequence(
                state,
                focus_obj,
                sequence,
                "suppressed native terminal focus speech",
            )

        captured_from_object = False
        if not captured_from_native:
            captured_from_object = _capture_restore_transaction_focus_from_object(
                state,
                focus_obj,
                "suppressed native speech",
            )

        if not captured_from_native and not captured_from_object:
            captured_from_native = _capture_restore_transaction_focus_from_sequence(
                state,
                focus_obj,
                sequence,
                "suppressed native focus speech",
            )

        if captured_from_native:
            log.info(
                "Captured restore focus from already-generated native speech: "
                "token=%s hwnd=%s focus=%s",
                state.get("token"),
                foreground_hwnd,
                state.get("captured_focus_summary", ""),
            )
    except Exception:
        log.debugWarning(
            "Unable to capture restore focus from native speech",
            exc_info=True,
        )

    state["suppressed_speech"] = state.get("suppressed_speech", 0) + 1
    count = state["suppressed_speech"]
    if count <= RESTORE_TRANSACTION_SPEECH_LOG_LIMIT:
        log.info(
            "Discarded native speech during MiniTray restore transaction: "
            "token=%s hwnd=%s phase=%s speech=%r",
            state.get("token"),
            foreground_hwnd,
            state.get("phase"),
            _plain_strings(sequence),
        )
    elif count == RESTORE_TRANSACTION_SPEECH_LOG_LIMIT + 1:
        log.info(
            "Further native restore speech logging suppressed: token=%s hwnd=%s",
            state.get("token"),
            foreground_hwnd,
        )
    return True, None


def _queue_minitray_announcement(
    kind,
    spoken_text,
    tail_ms=0,
    delay_ms=0,
    target_hwnd=0,
    target_pid=0,
):
    """Append a protected MiniTray result without interrupting an active one."""
    global _minitray_announcement_scheduled
    global _minitray_prioritize_next_hide

    if len(_minitray_announcement_queue) >= MINITRAY_QUEUE_LIMIT:
        # Keep recent state transitions. Dropping the oldest *pending* result is
        # preferable to cancelling the sentence already in the synthesizer.
        dropped = _minitray_announcement_queue.pop(0)
        if dropped.get("kind") in {"restore", "hide_focus"}:
            _drop_restore_transaction(
                dropped.get("restore_token", 0),
                "MiniTray queue overflow",
            )
        log.warning(
            "MiniTray announcement queue full; dropped oldest pending %s: %r",
            dropped.get("kind"),
            dropped.get("spoken_text"),
        )

    was_idle = not _minitray_queue_busy()
    item = {
        "kind": kind,
        "spoken_text": spoken_text,
        "tail_ms": max(0, int(tail_ms or 0)),
        "delay_ms": max(0, int(delay_ms or 0)),
        "target_hwnd": int(target_hwnd or 0),
        "target_pid": int(target_pid or 0),
        "attempt": 0,
        "restore_token": 0,
    }
    if kind in {"restore", "hide_focus"}:
        item["restore_token"] = _begin_restore_transaction(
            item["target_hwnd"],
            item["target_pid"],
            spoken_text,
        )
    # Restore and single-hide handoffs own one deterministic speech sequence:
    #   <status + exposed/restored title> -> fixed 80 ms BreakCommand -> focus.
    # Focus is frozen before speech starts; transition chatter is discarded for
    # the lifetime of the bounded focus transaction.
    item["estimate_ms"] = _estimate_minitray_speech_ms([spoken_text])
    if kind in {"restore", "hide_focus"}:
        item["estimate_ms"] += (
            RESTORE_TITLE_FOCUS_GAP_MS + RESTORE_FOCUS_MIN_MS
        )
    prioritize_hide = (
        kind in {"hide", "hide_focus"}
        and _minitray_prioritize_next_hide
    )
    if prioritize_hide:
        _minitray_announcement_queue.insert(0, item)
        _minitray_prioritize_next_hide = False
        log.info(
            "Prioritized newest MiniTray hide after Shift+Escape: kind=%s text=%r",
            kind,
            spoken_text,
        )
    else:
        _minitray_announcement_queue.append(item)

    pending_ms = sum(
        queued.get("estimate_ms", MINITRAY_QUEUE_MIN_SPEECH_MS)
        + queued.get("tail_ms", 0)
        + MINITRAY_QUEUE_GAP_MS
        for queued in _minitray_announcement_queue
    )
    _extend_quiet_for_minitray(pending_ms)

    if was_idle:
        # Clear unrelated speech once, before the first protected item. Further
        # MiniTray commands are appended and never call cancelSpeech.
        try:
            if kind in {"restore", "hide_focus"} and _orig_cancel_speech is not None:
                _orig_cancel_speech()
            else:
                speech.cancelSpeech()
        except Exception:
            log.debugWarning(
                "Unable to cancel ordinary speech before MiniTray queue",
                exc_info=True,
            )

    # A Shift+Escape supersede can leave unrelated pending MiniTray messages
    # while deliberately cancelling the active hide. In that state the queue is
    # not technically idle, but no callback owns it. Always schedule whenever
    # there is no active/scheduled owner so the prioritized new hide starts now.
    if not _minitray_announcement_active and not _minitray_announcement_scheduled:
        _schedule_next_minitray_announcement()

    log.info(
        "MiniTray announcement queued: kind=%s pending=%s active=%s text=%r",
        kind,
        len(_minitray_announcement_queue),
        _minitray_announcement_active,
        spoken_text,
    )


def _schedule_next_minitray_announcement():
    global _minitray_announcement_scheduled

    if (
        _minitray_announcement_active
        or _minitray_announcement_scheduled
        or not _minitray_announcement_queue
    ):
        return
    _minitray_announcement_scheduled = True
    item = _minitray_announcement_queue[0]
    generation = _minitray_announcement_generation
    core.callLater(
        item.get("delay_ms", 0),
        _start_next_minitray_announcement,
        generation,
    )



def _start_next_minitray_announcement(generation):
    global _minitray_announcement_active
    global _minitray_announcement_scheduled
    global _minitray_current_announcement
    global _quiet_until

    if generation != _minitray_announcement_generation:
        return
    _minitray_announcement_scheduled = False
    if _minitray_announcement_active or not _minitray_announcement_queue:
        return

    item = _minitray_announcement_queue[0]
    title_sequence = [item["spoken_text"]]
    focus_sequence = []
    focus_source = "unavailable"

    if item["kind"] in {"restore", "hide_focus"}:
        ready, ready_reason = _restore_transaction_sample(item)
        if not ready:
            _minitray_announcement_scheduled = True
            wait_ms = max(1, int(item.pop("restore_wait_ms", RESTORE_TRANSACTION_POLL_MS)))
            core.callLater(
                wait_ms,
                _start_next_minitray_announcement,
                generation,
            )
            return

        state = _restore_transactions.get(item.get("restore_token", 0))
        if state is not None:
            state["phase"] = "announcing"

        if int(item.get("restore_token", 0) or 0) in _browser_restore_guard_tokens:
            _stop_active_say_all("browser restore title+focus")

        # A single-hide sample has just frozen a meaningful focus sequence.
        # Re-querying the provider again at the speech boundary can cost hundreds
        # of milliseconds in Firefox/Chromium/Explorer even though the answer is
        # already settled. Reuse that frozen sequence for hide_focus; restore
        # retains its final boundary snapshot because restored providers can still
        # be coming online during their longer activation path. If hide_focus was
        # seeded only from a transaction event (for example a terminal prompt),
        # settled_focus_sequence is not populated yet, so the cheap transaction
        # copy below still runs.
        if not (
            item.get("kind") == "hide_focus"
            and item.get("settled_focus_sequence")
        ):
            _capture_restore_focus_snapshot(item, "speech-boundary")
        else:
            log.debug(
                "MiniTray hide_focus reused pre-title frozen focus at speech boundary: "
                "token=%s hwnd=%s",
                item.get("restore_token", 0),
                item.get("target_hwnd", 0),
            )
        focus_sequence = list(item.get("settled_focus_sequence", []) or [])
        focus_source = item.get("settled_focus_source", "unavailable")

        # Derive one structural context level from the actual accessibility ancestor
        # of the focused object. There is no hard-coded spoken fallback: if the
        # application exposes no DOCUMENT/LIST/TREE/TABLE/GRID/TABCONTROL ancestor,
        # only the focused leaf is announced.
        container_sequence, container_source = ([], "already included")
        if not item.get("settled_context_included"):
            container_sequence, container_source = (
                _build_focus_container_sequence(
                    item.get("settled_focus_object"),
                    item.get("target_hwnd", 0),
                )
            )
        if focus_sequence and container_sequence:
            focus_sequence = container_sequence + focus_sequence
            focus_source = "detected structural container (%s) + %s" % (
                container_source, focus_source
            )

        log.info(
            "MiniTray queued focus transaction ready: "
            "token=%s hwnd=%s pid=%s reason=%s focusItems=%s focusSource=%s",
            item.get("restore_token", 0),
            item["target_hwnd"],
            item["target_pid"],
            ready_reason,
            len(focus_sequence),
            focus_source,
        )

    _minitray_announcement_queue.pop(0)
    _minitray_announcement_active = True
    _minitray_current_announcement = item

    if item["kind"] in {"restore", "hide_focus"} and focus_sequence:
        # The title and focus are one speech sequence. BreakCommand is passed
        # directly to the synth, so the only intentional audible gap is fixed
        # and never depends on a guessed title duration.
        speech_sequence = (
            title_sequence
            + [BreakCommand(time=RESTORE_TITLE_FOCUS_GAP_MS)]
            + focus_sequence
        )
        title_ms = _estimate_minitray_speech_ms(title_sequence)
        focus_ms = _estimate_focus_speech_ms(focus_sequence)
        duration_ms = title_ms + RESTORE_TITLE_FOCUS_GAP_MS + focus_ms
    else:
        speech_sequence = title_sequence
        focus_ms = 0
        duration_ms = _estimate_minitray_speech_ms(speech_sequence)

    item["actual_duration_ms"] = duration_ms
    item["title_queue_end"] = time.monotonic() + duration_ms / 1000.0
    _quiet_until = max(
        _quiet_until,
        time.monotonic() + (duration_ms + item["tail_ms"]) / 1000.0,
    )

    try:
        _orig_speak(speech_sequence)
        log.info(
            "MiniTray announcement started: kind=%s durationMs=%s remaining=%s "
            "text=%r focusIncluded=%s focusItems=%s focusGapMs=%s focusSource=%s",
            item["kind"],
            duration_ms,
            len(_minitray_announcement_queue),
            item["spoken_text"],
            bool(focus_sequence),
            len(focus_sequence),
            RESTORE_TITLE_FOCUS_GAP_MS if focus_sequence else 0,
            focus_source,
        )
    except Exception:
        log.exception(
            "Unable to speak queued MiniTray announcement: %r",
            item["spoken_text"],
        )
        duration_ms = 1

    core.callLater(
        duration_ms,
        _finish_minitray_announcement,
        generation,
    )


def _finish_minitray_announcement(generation):
    global _minitray_announcement_active
    global _minitray_current_announcement

    if generation != _minitray_announcement_generation:
        return
    item = _minitray_current_announcement
    _minitray_current_announcement = None
    _minitray_announcement_active = False
    if item is not None:
        if item.get("kind") in {"restore", "hide_focus"}:
            _drop_restore_transaction(
                item.get("restore_token", 0),
                "%s title+focus slot completed" % item.get("kind", "focus"),
            )
        log.info(
            "MiniTray announcement slot completed: kind=%s pending=%s text=%r",
            item.get("kind"),
            len(_minitray_announcement_queue),
            item.get("spoken_text"),
        )
    if _minitray_announcement_queue:
        core.callLater(
            MINITRAY_QUEUE_GAP_MS,
            _schedule_next_minitray_announcement,
        )




def _parse_hide_final(text):
    """Return (quiet-tail milliseconds, spoken text), or None."""
    if not text or not text.startswith(HIDE_FINAL_PREFIX):
        return None
    payload = text[len(HIDE_FINAL_PREFIX):]
    if payload.endswith(CLOSE_CHAR):
        payload = payload[:-1]
    try:
        tail_text, spoken_text = payload.split(":", 1)
        tail_ms = max(0, min(int(tail_text), MAX_QUIET_MS))
        return tail_ms, spoken_text
    except (TypeError, ValueError):
        return None


def _parse_hide_focus(text):
    """Return (quiet tail, exposed HWND, PID, spoken text), or None.

    This protocol is used only by single-window Shift+Escape hiding.  The text
    already contains ``<hidden app> hidden. <exposed title>``; HWND/PID identify
    the newly exposed window whose focused control should follow it.
    """
    if not text or not text.startswith(HIDE_FOCUS_PREFIX):
        return None
    payload = text[len(HIDE_FOCUS_PREFIX):]
    if payload.endswith(CLOSE_CHAR):
        payload = payload[:-1]
    try:
        tail_text, hwnd_text, pid_text, spoken_text = payload.split(":", 3)
        tail_ms = max(0, min(int(tail_text), MAX_QUIET_MS))
        return tail_ms, int(hwnd_text), int(pid_text), spoken_text
    except (TypeError, ValueError):
        return None




def _parse_native_restore(text):
    """Return (HWND, PID, optional spoken prefix) for a MiniTray restore handoff."""
    if not text or not text.startswith(NATIVE_RESTORE_PREFIX):
        return None
    payload = text[len(NATIVE_RESTORE_PREFIX):]
    if payload.endswith(CLOSE_CHAR):
        payload = payload[:-1]
    try:
        parts = payload.split(":", 2)
        if len(parts) < 2:
            return None
        hwnd_text, pid_text = parts[0], parts[1]
        spoken_prefix = parts[2].strip() if len(parts) >= 3 else ""
        return int(hwnd_text), int(pid_text), spoken_prefix
    except (TypeError, ValueError):
        return None


def _clear_native_restore_handoff():
    global _native_restore_target_hwnd
    global _native_restore_target_pid
    global _native_restore_until
    _native_restore_target_hwnd = 0
    _native_restore_target_pid = 0
    _native_restore_until = 0.0


def _clear_native_restore_passthrough():
    global _native_restore_passthrough_hwnd
    global _native_restore_passthrough_until
    _native_restore_passthrough_hwnd = 0
    _native_restore_passthrough_until = 0.0


def _native_restore_passthrough_active():
    """True while NVDA should process the restored target exactly natively."""
    global _native_restore_passthrough_hwnd
    global _native_restore_passthrough_until

    if not _native_restore_passthrough_until:
        return False
    now = time.monotonic()
    if now >= _native_restore_passthrough_until:
        _clear_native_restore_passthrough()
        return False
    try:
        foreground_hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground_hwnd = 0
    if foreground_hwnd and foreground_hwnd != _native_restore_passthrough_hwnd:
        _clear_native_restore_passthrough()
        return False
    return True


def _deterministic_restore_state_for_hwnd(hwnd=0):
    state = _deterministic_restore_state
    if not state:
        return None
    now = time.monotonic()
    if state.get("phase") == "done":
        return None
    if now >= state.get("expires_at", 0.0):
        return state
    hwnd = int(hwnd or 0)
    if hwnd and hwnd != int(state.get("hwnd", 0) or 0):
        return None
    return state


def _sequence_has_say_all_callback(sequence):
    for item in sequence:
        if not isinstance(item, CallbackCommand):
            continue
        name = str(getattr(item, "name", "") or "").casefold()
        if "say-all" in name or "sayall" in name:
            return True
    return False


def _sanitize_native_focus_sequence(sequence, title):
    """Return replay-safe native speech with title/callback plumbing removed."""
    title_norm = (title or "").strip().casefold()
    result = []
    for item in sequence:
        if isinstance(item, CallbackCommand):
            # Never replay callbacks generated by Say All or other NVDA state
            # machines. The text/roles around them are enough for focus speech.
            continue
        if isinstance(item, str):
            value = item.strip()
            if not value:
                continue
            norm = value.casefold()
            if title_norm and (
                norm == title_norm
                or norm.startswith(title_norm + " - ")
                or norm.startswith(title_norm + " — ")
            ):
                continue
            result.append(value)
        else:
            result.append(item)
    return result


def _native_multiline_edit_needs_caret_line(sequence):
    """True when native focus speech contains a whole multiline edit value.

    Some editor providers (notably Scintilla, but this is intentionally
    application-independent) put the entire selection/document into the
    focus utterance.  Normal short multiline controls such as chat composers
    are left alone.
    """
    strings = [
        item for item in _plain_strings(sequence or [])
        if isinstance(item, str) and item
    ]
    if not strings:
        return False
    joined = " ".join(value.strip().casefold() for value in strings)
    if "edit" not in joined or "multi line" not in joined:
        return False
    for value in strings:
        if "\n" in value or "\r" in value or len(value) > 240:
            return True
    return False


def _normalize_multiline_edit_to_caret_line(sequence, obj):
    """Replace a whole-document edit value with the actual caret line.

    This is the only deterministic restore normalization that reads text from
    the focused object. It is bounded to POSITION_CARET + UNIT_LINE and is
    never an accessibility-tree traversal.
    """
    if not _native_multiline_edit_needs_caret_line(sequence):
        return list(sequence or []), False

    line_text = ""
    if obj is not None:
        try:
            line_text, _text_obj, _position = _line_text_from_object(obj)
        except Exception:
            line_text = ""

    # Keep the control semantics, but never replay the giant selected value.
    result = ["edit", "multi line"]
    result.append(line_text if line_text else "blank")
    return result, True


def _native_focus_sequence_score(sequence, title, focus_context=False):
    strings = [
        item.strip()
        for item in _plain_strings(sequence)
        if isinstance(item, str) and item.strip()
    ]
    if not strings:
        return 0

    title_norm = (title or "").strip().casefold()
    filtered = []
    for value in strings:
        norm = value.casefold()
        if title_norm and (
            norm == title_norm
            or norm.startswith(title_norm + " - ")
            or norm.startswith(title_norm + " — ")
        ):
            continue
        filtered.append(value)
    if not filtered:
        return 0

    joined = " ".join(filtered).casefold()
    generic = {
        "window", "region", "application", "document", "main landmark",
        "landmark", "pane", "list", "list item", "grouping", "clickable",
        "unknown",
    }
    non_generic = [
        value for value in filtered if value.casefold() not in generic
    ]

    control_markers = (
        " edit", "button", "terminal", "tree item", "list item", "combo box",
        "check box", "checkbox", "radio button", "link", "tab", "menu item",
        "slider", "spin button", "gridcell", "table", "text field",
        "multi line",
    )

    score = 1
    if non_generic:
        score = 4
    if any(marker in (" " + joined) for marker in control_markers):
        score = max(score, 5)
    if focus_context:
        score += 2
    return score


def _schedule_deterministic_restore_delivery(state, delay_ms=None):
    if not state or state is not _deterministic_restore_state:
        return
    if state.get("phase") != "capturing":
        return
    state["candidate_generation"] = int(state.get("candidate_generation", 0)) + 1
    generation = state["candidate_generation"]
    if delay_ms is None:
        delay_ms = DETERMINISTIC_RESTORE_STABLE_MS
    core.callLater(
        max(1, int(delay_ms)),
        _deliver_deterministic_restore_if_stable,
        int(state.get("generation", 0)),
        generation,
    )


def _deterministic_restore_browser_virtual_caret_tree(state):
    """Build a bounded browse-mode ancestry chain for a restored browser document.

    MiniTray restoration can return keyboard focus to the browser DOCUMENT while
    NVDA's useful position is the virtual/browse caret.  In that state Chromium
    may emit only ``document`` during the restore even though the virtual buffer
    already knows a meaningful descendant such as a landmark, section, link, or
    separator.  Walk only the current navigator object's parent chain (never the
    whole accessibility subtree) and ask NVDA for the normal focus presentation
    of each object.  This gives us the same root -> descendant vocabulary NVDA
    itself uses, while the strict item/character bounds prevent a fresh page
    buffer from turning into Say All.
    """
    if not state or state.get("phase") != "capturing":
        return []
    target_hwnd = int(state.get("hwnd", 0) or 0)
    if not target_hwnd:
        return []

    try:
        nav = api.getNavigatorObject()
    except Exception:
        nav = None
    if nav is None:
        return []
    try:
        if int(_root_window_handle(nav) or 0) != target_hwnd:
            return []
    except Exception:
        return []

    interceptor = None
    try:
        interceptor = getattr(nav, "treeInterceptor", None)
    except Exception:
        interceptor = None
    if interceptor is None:
        try:
            focus_obj = api.getFocusObject()
            if focus_obj is not None and int(_root_window_handle(focus_obj) or 0) == target_hwnd:
                interceptor = getattr(focus_obj, "treeInterceptor", None)
        except Exception:
            interceptor = None
    if not isinstance(interceptor, treeInterceptorHandler.DocumentTreeInterceptor):
        return []
    try:
        # In focus mode the real focused control is authoritative and is already
        # handled by the normal score-7 gainFocus capture path.
        if interceptor.passThrough:
            return []
    except Exception:
        return []

    # Collect only the navigator ancestry inside this top-level window.
    nodes = []
    seen = set()
    current = nav
    document_role = getattr(getattr(controlTypes, "Role", None), "DOCUMENT", None)
    for _depth in range(12):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        try:
            root_hwnd = int(_root_window_handle(current) or 0)
        except Exception:
            root_hwnd = 0
        if root_hwnd and root_hwnd != target_hwnd:
            break
        nodes.append(current)
        try:
            if document_role is not None and current.role == document_role:
                break
        except Exception:
            pass
        try:
            current = current.parent
        except Exception:
            break
    if not nodes:
        return []
    nodes.reverse()

    result = []
    result_norms = []
    for node in nodes:
        try:
            sequence = list(
                speech.getObjectSpeech(
                    node,
                    reason=controlTypes.OutputReason.FOCUS,
                )
            )
        except Exception:
            continue
        sequence = _focus_hierarchy_strip_window_prefix(sequence, target_hwnd)
        sequence = _freeze_focus_speech_sequence(sequence)
        strings = [item.strip() for item in _plain_strings(sequence) if item and item.strip()]
        if not strings:
            continue

        # A single ancestry object should never contribute a paragraph/page-sized
        # payload to the restore.  The complete accepted hierarchy is bounded by
        # the same limits used by the Alt+Tab native-tree fallback.
        if len(strings) > 8 or sum(len(item) for item in strings) > 320:
            continue
        for value in strings:
            norm = _focus_hierarchy_norm(value)
            if not norm or norm in {"window", "application"}:
                continue
            if result_norms and norm == result_norms[-1]:
                continue
            if len(result) >= FOCUS_HIERARCHY_NATIVE_TREE_MAX_ITEMS:
                break
            projected = sum(len(item) for item in result) + len(value)
            if projected > FOCUS_HIERARCHY_NATIVE_TREE_MAX_CHARS:
                break
            result.append(value)
            result_norms.append(norm)

    if not result:
        return []

    # The native restore capture may already have supplied DOCUMENT before the
    # navigator ancestry becomes available. Preserve it as the root if needed.
    candidate_norms = {
        _focus_hierarchy_norm(item)
        for item in _plain_strings(state.get("candidate_sequence") or [])
        if _focus_hierarchy_norm(item)
    }
    result_norm_set = set(result_norms)
    if "document" in candidate_norms and "document" not in result_norm_set:
        result.insert(0, "document")
        result_norms.insert(0, "document")

    # Do not call DOCUMENT alone a descendant tree. There must be at least one
    # deeper virtual-caret object (SECTION is useful here even though it is a
    # structural role rather than a keyboard-focus leaf).
    non_root = [
        norm for norm in result_norms
        if norm not in {"document", "busy", "window", "application"}
    ]
    if not non_root:
        return []
    return result


def _capture_deterministic_restore_browser_hierarchy(state, source="browse caret"):
    """Refresh the restored browser's bounded virtual-caret hierarchy."""
    tree = _deterministic_restore_browser_virtual_caret_tree(state)
    if not tree:
        return False
    current = list(state.get("browser_hierarchy_sequence") or [])
    current_key = _focus_hierarchy_sequence_identity(current)
    new_key = _focus_hierarchy_sequence_identity(tree)
    if current_key == new_key:
        return True

    # Prefer a richer chain; a shorter chain may be a transient buffer rebuild.
    if current and len(_plain_strings(tree)) < len(_plain_strings(current)):
        return True
    state["browser_hierarchy_sequence"] = list(tree)
    state["browser_hierarchy_at"] = time.monotonic()
    state["browser_hierarchy_source"] = source
    log.info(
        "Captured deterministic MiniTray browser descendant tree: hwnd=%s source=%s speech=%r",
        state.get("hwnd", 0),
        source,
        _plain_strings(tree),
    )
    _schedule_deterministic_restore_delivery(
        state,
        delay_ms=FOCUS_HIERARCHY_NATIVE_TREE_STABLE_MS,
    )
    return True


def _minitray_native_restore_strip_title_prefix(sequence, state):
    """Apply the same post-title normalization used by Alt+Tab.

    MiniTray has already spoken the restored top-level title once.  Native NVDA
    may replay that exact title as ``<title>, window``, title-only, or as the
    prefix of a useful focus utterance such as ``<title>, document``.  Remove
    only that exact leading title token (and an immediately following WINDOW
    role), preserving every remaining native speech item and command.
    """
    if not state:
        return list(sequence), False, False
    # Reuse the Alt+Tab helper by exposing the same state key.  It is purely a
    # leading-title transform and does not depend on the task switcher.
    state["title_text"] = (state.get("title", "") or "").strip()
    return _alt_tab_strip_selected_title_prefix(sequence, state)


def _minitray_native_restore_title_sequence(state):
    title = (state.get("title", "") or "").strip()
    if not title:
        title = _window_text(int(state.get("hwnd", 0) or 0)).strip()
        state["title"] = title
    prefix = (state.get("spoken_prefix", "") or "").strip()
    if prefix and title:
        prefix_norm = _alt_tab_text_norm(prefix.rstrip(". "))
        title_norm = _alt_tab_text_norm(title)
        # If the compatibility command already contains the title, do not
        # repeat it.  Otherwise keep the status prefix and title in one phrase.
        if prefix_norm == title_norm or prefix_norm.endswith(title_norm):
            return [prefix]
        return ["%s. %s" % (prefix.rstrip(". "), title)]
    if prefix:
        return [prefix]
    if title:
        return [title]
    return []


def _minitray_trigger_ctrl_guard_active(state=None):
    """True only while the Ctrl already held at MiniTray restore arm is still down.

    A newly pressed Ctrl after release must retain NVDA's normal immediate
    stop-speech behavior.  The release poll normally clears the guard first;
    the synchronous key-state check here also closes any timer race.
    """
    if state is None:
        state = _deterministic_restore_state
    if (
        state is None
        or state.get("phase") != "capturing"
        or not state.get("trigger_ctrl_guard_active")
    ):
        return False
    if not _control_key_is_down():
        state["trigger_ctrl_guard_active"] = False
        state["trigger_ctrl_released_at"] = time.monotonic()
        log.info(
            "MiniTray triggering Ctrl released; normal Ctrl cancellation restored: "
            "generation=%s hwnd=%s",
            state.get("generation", 0),
            state.get("hwnd", 0),
        )
        return False
    return True


def _minitray_poll_trigger_ctrl_release(generation):
    state = _deterministic_restore_state
    if (
        state is None
        or state.get("phase") != "capturing"
        or int(state.get("generation", 0) or 0) != int(generation or 0)
        or not state.get("trigger_ctrl_guard_active")
    ):
        return
    if not _minitray_trigger_ctrl_guard_active(state):
        return
    core.callLater(
        MINITRAY_TRIGGER_CTRL_RELEASE_POLL_MS,
        _minitray_poll_trigger_ctrl_release,
        generation,
    )


def _minitray_native_restore_clear_terminal_placeholder(state):
    state["terminal_placeholder_sequence"] = None
    state["terminal_placeholder_args"] = ()
    state["terminal_placeholder_kwargs"] = {}
    state["terminal_placeholder_token"] = int(
        state.get("terminal_placeholder_token", 0) or 0
    ) + 1


def _minitray_native_restore_release_terminal_placeholder(generation, token):
    """Release a real blank terminal only if no better prompt arrived in time."""
    state = _deterministic_restore_state
    if (
        state is None
        or state.get("phase") != "capturing"
        or int(state.get("generation", 0) or 0) != int(generation or 0)
        or int(state.get("terminal_placeholder_token", 0) or 0) != int(token or 0)
    ):
        return
    sequence = state.get("terminal_placeholder_sequence")
    if not sequence:
        return
    args = tuple(state.get("terminal_placeholder_args") or ())
    kwargs = dict(state.get("terminal_placeholder_kwargs") or {})
    _minitray_native_restore_clear_terminal_placeholder(state)
    _minitray_native_restore_note_focus_speech(state, sequence)
    log.info(
        "Released settled blank terminal MiniTray restore focus after prompt hold: "
        "generation=%s hwnd=%s speech=%r",
        generation,
        state.get("hwnd", 0),
        _plain_strings(sequence),
    )
    _orig_speak(sequence, *args, **kwargs)


def _minitray_native_restore_maybe_hold_terminal_placeholder(
    state, sequence, args, kwargs, target_hwnd
):
    """Hold transient ``edit, blank`` console focus while the prompt settles.

    The ordinary deterministic window-focus path already uses the same bounded
    terminal-blank hold.  MiniTray native restore now applies it before allowing
    the initial native focus utterance through, preventing ``edit, blank`` from
    racing the authoritative PowerShell prompt.
    """
    if not _window_focus_sequence_is_terminal_blank(sequence, target_hwnd):
        if state.get("terminal_placeholder_sequence") is not None:
            log.info(
                "Discarded transient blank terminal MiniTray restore placeholder: "
                "generation=%s hwnd=%s replacement=%r",
                state.get("generation", 0),
                target_hwnd,
                _plain_strings(sequence),
            )
            _minitray_native_restore_clear_terminal_placeholder(state)
        return False

    frozen = _freeze_focus_speech_sequence(list(sequence))
    state["terminal_placeholder_sequence"] = frozen
    state["terminal_placeholder_args"] = tuple(args)
    state["terminal_placeholder_kwargs"] = dict(kwargs)
    state["terminal_placeholder_token"] = int(
        state.get("terminal_placeholder_token", 0) or 0
    ) + 1
    token = int(state["terminal_placeholder_token"])
    log.info(
        "Held transient blank terminal MiniTray restore focus for prompt settle: "
        "generation=%s hwnd=%s holdMs=%s speech=%r",
        state.get("generation", 0),
        target_hwnd,
        WINDOW_FOCUS_TERMINAL_BLANK_HOLD_MS,
        _plain_strings(frozen),
    )
    core.callLater(
        WINDOW_FOCUS_TERMINAL_BLANK_HOLD_MS,
        _minitray_native_restore_release_terminal_placeholder,
        int(state.get("generation", 0) or 0),
        token,
    )
    return True


def _minitray_native_restore_speak_title(state, source="restore foreground"):
    if not state or state.get("phase") != "capturing":
        return False
    if state.get("title_spoken"):
        return True
    title_sequence = _minitray_native_restore_title_sequence(state)
    if not title_sequence:
        return False
    _stop_active_say_all("MiniTray native restore title")
    try:
        _orig_speak(title_sequence)
    except Exception:
        log.exception("Unable to speak MiniTray native restore title")
        return False
    state["title_spoken"] = True
    state["title_spoken_at"] = time.monotonic()
    log.info(
        "MiniTray restore title spoken with Alt+Tab parity: hwnd=%s source=%s speech=%r",
        state.get("hwnd", 0),
        source,
        _plain_strings(title_sequence),
    )
    return True


def _minitray_native_restore_idle_finished(generation, serial):
    state = _deterministic_restore_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return
    if state.get("phase") != "capturing":
        return
    if int(state.get("native_focus_serial", 0) or 0) != int(serial):
        return
    if not state.get("native_focus_seen"):
        return
    until = float(state.get("native_focus_idle_until", 0.0) or 0.0)
    now = time.monotonic()
    if now < until:
        core.callLater(
            max(1, int((until - now) * 1000)),
            _minitray_native_restore_idle_finished,
            generation,
            serial,
        )
        return
    _finish_deterministic_restore(generation, "native focus announcement idle")


def _minitray_native_restore_note_focus_speech(state, sequence):
    state["native_focus_seen"] = True
    state["native_focus_serial"] = int(state.get("native_focus_serial", 0) or 0) + 1
    serial = int(state["native_focus_serial"])
    state["native_focus_idle_until"] = (
        time.monotonic() + ALT_TAB_NATIVE_FOCUS_IDLE_MS / 1000.0
    )
    log.info(
        "Passing native MiniTray restore focus speech with Alt+Tab parity: "
        "generation=%s serial=%s speech=%r",
        state.get("generation", 0),
        serial,
        _plain_strings(sequence),
    )
    core.callLater(
        ALT_TAB_NATIVE_FOCUS_IDLE_MS,
        _minitray_native_restore_idle_finished,
        int(state.get("generation", 0) or 0),
        serial,
    )


def _minitray_native_restore_clear_structural_hold(state):
    state["native_structural_focus_pending"] = False
    state["native_structural_focus_obj"] = None
    state["native_structural_held_speech"] = None
    state["native_structural_hold_token"] = int(
        state.get("native_structural_hold_token", 0) or 0
    ) + 1


def _minitray_native_restore_discard_structural(state, reason):
    held = state.get("native_structural_held_speech")
    if held is not None:
        try:
            held_sequence = held[0]
        except Exception:
            held_sequence = []
        log.info(
            "Discarded transient Chromium structural MiniTray restore speech: "
            "generation=%s reason=%s speech=%r",
            state.get("generation", 0),
            reason,
            _plain_strings(held_sequence),
        )
    _minitray_native_restore_clear_structural_hold(state)


def _minitray_native_restore_release_structural(generation, token):
    state = _deterministic_restore_state
    if state is None or int(state.get("generation", 0) or 0) != int(generation):
        return
    if state.get("phase") != "capturing":
        return
    if int(state.get("native_structural_hold_token", 0) or 0) != int(token):
        return
    held = state.get("native_structural_held_speech")
    if held is None:
        _minitray_native_restore_clear_structural_hold(state)
        return
    sequence, args, kwargs = held
    _minitray_native_restore_clear_structural_hold(state)
    _minitray_native_restore_note_focus_speech(state, sequence)
    log.info(
        "Released settled Chromium structural MiniTray restore speech unchanged: "
        "generation=%s speech=%r",
        generation,
        _plain_strings(sequence),
    )
    _orig_speak(sequence, *args, **kwargs)


def _minitray_native_restore_note_focus_event(state, obj):
    generation = int(state.get("generation", 0) or 0)
    _native_focus_note_focus_event(state, obj, "minitray")
    if _alt_tab_is_chromium_structural_focus(obj):
        if state.get("native_structural_focus_pending"):
            _minitray_native_restore_discard_structural(
                state, "superseded by newer structural focus event"
            )
        state["native_structural_focus_pending"] = True
        state["native_structural_focus_obj"] = obj
        state["native_structural_held_speech"] = None
        state["native_structural_hold_token"] = int(
            state.get("native_structural_hold_token", 0) or 0
        ) + 1
        log.info(
            "Holding first Chromium structural MiniTray restore utterance for settle: "
            "generation=%s holdMs=%s object=%s",
            generation,
            ALT_TAB_CHROMIUM_STRUCTURAL_HOLD_MS,
            _focus_object_summary(obj),
        )
    elif state.get("native_structural_focus_pending"):
        _minitray_native_restore_discard_structural(
            state,
            "superseded by descendant/non-structural gainFocus: %s"
            % _focus_object_summary(obj),
        )


def _minitray_native_restore_maybe_hold_structural(state, sequence, args, kwargs):
    if not state.get("native_structural_focus_pending"):
        return False
    held = state.get("native_structural_held_speech")
    if held is None:
        frozen = list(sequence)
        state["native_structural_held_speech"] = (
            frozen,
            tuple(args),
            dict(kwargs),
        )
        token = int(state.get("native_structural_hold_token", 0) or 0)
        core.callLater(
            ALT_TAB_CHROMIUM_STRUCTURAL_HOLD_MS,
            _minitray_native_restore_release_structural,
            int(state.get("generation", 0) or 0),
            token,
        )
        log.info(
            "Held first Chromium structural MiniTray restore focus speech: "
            "generation=%s holdMs=%s speech=%r",
            state.get("generation", 0),
            ALT_TAB_CHROMIUM_STRUCTURAL_HOLD_MS,
            _plain_strings(frozen),
        )
        return True
    _minitray_native_restore_discard_structural(
        state,
        "subsequent native focus utterance arrived during structural settle",
    )
    return False


def _handle_minitray_native_restore_speech(sequence, args, kwargs):
    """Pass restored-window native NVDA speech exactly as Alt+Tab does."""
    state = _deterministic_restore_state
    if not state or state.get("phase") != "capturing":
        return False
    try:
        foreground_hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground_hwnd = 0
    if foreground_hwnd != int(state.get("hwnd", 0) or 0):
        return False

    try:
        focus_obj = api.getFocusObject()
    except Exception:
        focus_obj = None
    if focus_obj is not None and _object_is_notification_area(focus_obj):
        _arm_minitray_tray_focus_post_guard(state.get("hwnd", 0))
        log.info(
            "Suppressed notification-area speech at MiniTray restore boundary: "
            "generation=%s hwnd=%s speech=%r",
            state.get("generation", 0),
            foreground_hwnd,
            _plain_strings(sequence),
        )
        return True

    if _sequence_has_say_all_callback(sequence):
        _stop_active_say_all("MiniTray native restore")
        log.info(
            "Suppressed Say All speech during MiniTray native restore: hwnd=%s",
            foreground_hwnd,
        )
        return True

    _minitray_native_restore_speak_title(state, "first native focus speech")
    native_sequence, stripped, removed_window = (
        _minitray_native_restore_strip_title_prefix(sequence, state)
    )
    if stripped:
        log.info(
            "Stripped repeated MiniTray restored-window title prefix: "
            "generation=%s removedWindow=%s original=%r remainder=%r",
            state.get("generation", 0),
            removed_window,
            _plain_strings(sequence),
            _plain_strings(native_sequence),
        )
    if not any(isinstance(item, str) and item.strip() for item in native_sequence):
        return True

    if state.get("appmodule_focus_normalizer_active"):
        log.info(
            "Suppressed raw native MiniTray focus while appModule normalization owns target: "
            "generation=%s speech=%r",
            state.get("generation", 0), _plain_strings(native_sequence),
        )
        return True

    # ConsoleHost can briefly expose its Text Area as ``edit, blank`` before the
    # PowerShell appModule/native terminal path resolves the actual prompt.  Hold
    # that placeholder for the same bounded settle interval used by the generic
    # window-focus transaction; any real prompt/nonblank focus replaces it.
    if _minitray_native_restore_maybe_hold_terminal_placeholder(
        state, native_sequence, args, kwargs, foreground_hwnd
    ):
        return True

    if _minitray_native_restore_maybe_hold_structural(
        state, native_sequence, args, kwargs
    ):
        return True

    if _alt_tab_or_minitray_filter_repeated_terminal_prompt(
        state, native_sequence, foreground_hwnd, "minitray"
    ):
        return True

    if _native_focus_should_suppress_immediate_repeat(
        state, native_sequence, foreground_hwnd, "minitray"
    ):
        return True

    _minitray_native_restore_note_focus_speech(state, native_sequence)
    _orig_speak(native_sequence, *args, **kwargs)
    return True


def _minitray_native_restore_replay_focus(generation):
    """Request one native gainFocus only when restore produced no focus speech."""
    state = _deterministic_restore_state
    if (
        not state
        or state.get("phase") != "capturing"
        or int(state.get("generation", 0) or 0) != int(generation)
        or state.get("native_focus_seen")
    ):
        return
    try:
        foreground_hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground_hwnd = 0
    if foreground_hwnd != int(state.get("hwnd", 0) or 0):
        return

    obj = None
    source = "unavailable"
    try:
        obj, source = _get_real_focus_object()
        obj, chain_source = _descend_minitray_restore_focus_chain(obj, foreground_hwnd)
        if chain_source:
            source = "%s -> %s" % (source, chain_source)
    except Exception:
        obj = None
    try:
        root_hwnd = int(_root_window_handle(obj) or 0) if obj is not None else 0
    except Exception:
        root_hwnd = 0
    if obj is None or root_hwnd != foreground_hwnd or _generic_focus_is_container_only(obj):
        try:
            resolved, resolved_source = _resolve_restore_focus_object(foreground_hwnd)
        except Exception:
            resolved, resolved_source = None, "unavailable"
        if resolved is not None:
            obj = resolved
            source = resolved_source
            try:
                root_hwnd = int(_root_window_handle(obj) or 0)
            except Exception:
                root_hwnd = 0
    if obj is None or root_hwnd != foreground_hwnd:
        return

    state["replay_requested"] = int(state.get("replay_requested", 0) or 0) + 1
    eventHandler.queueEvent("gainFocus", obj)
    log.info(
        "Queued native gainFocus replay for MiniTray Alt+Tab-parity restore: "
        "generation=%s hwnd=%s source=%s object=%s",
        generation,
        foreground_hwnd,
        source,
        _focus_object_summary(obj),
    )


def _minitray_native_restore_hard_deadline(generation):
    state = _deterministic_restore_state
    if (
        not state
        or state.get("phase") != "capturing"
        or int(state.get("generation", 0) or 0) != int(generation)
    ):
        return
    _minitray_native_restore_speak_title(state, "hard deadline")
    if state.get("native_focus_seen"):
        # The normal idle callback owns completion once native speech exists.
        return
    _finish_deterministic_restore(generation, "native focus hard timeout")


def _capture_deterministic_restore_speech(sequence):
    state = _deterministic_restore_state
    if not state or state.get("phase") not in ("capturing", "delivered"):
        return False

    try:
        foreground_hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground_hwnd = 0
    if foreground_hwnd != int(state.get("hwnd", 0) or 0):
        return False

    if _sequence_has_say_all_callback(sequence):
        _stop_active_say_all("deterministic MiniTray restore")
        log.info(
            "Suppressed Say All speech during deterministic restore: hwnd=%s",
            foreground_hwnd,
        )
        return True

    if state.get("phase") == "delivered":
        # Keep late web/foreground chatter from interrupting the single result.
        return True

    now = time.monotonic()
    focus_context = bool(
        state.get("focus_event_depth", 0)
        or now < float(state.get("focus_tail_until", 0.0) or 0.0)
    )
    candidate = _sanitize_native_focus_sequence(
        sequence,
        state.get("title", ""),
    )
    # The captured NVDA focus sequence can contain a CancellableSpeech command
    # tied to the live focus/object state.  A later native focus transition can
    # invalidate that command even when our cancelSpeech wrapper suppresses the
    # explicit cancellation, truncating the deterministic replay.  Freeze the
    # candidate before scoring/storing it so replay contains only stable speech.
    candidate = _freeze_focus_speech_sequence(candidate)

    # If a multiline editor sends its entire document/selection as focus
    # speech, reduce only that oversized value to the current caret line.
    # The object is the one already delivered by NVDA's real gainFocus event;
    # no descendant search or getObjectSpeech call is performed here.
    focus_obj = state.get("last_focus_obj") if focus_context else None
    candidate, line_normalized = _normalize_multiline_edit_to_caret_line(
        candidate,
        focus_obj,
    )
    score = _native_focus_sequence_score(
        candidate,
        state.get("title", ""),
        focus_context=focus_context,
    )

    # Keep the browser virtual-caret ancestry warm while native restore speech
    # arrives. This is only used when the real keyboard focus remains the
    # document/container and therefore cannot replace a genuine focused control.
    _capture_deterministic_restore_browser_hierarchy(
        state,
        source="native restore speech",
    )

    # Replaying gainFocus on a browser DOCUMENT can synchronously build a new
    # virtual buffer. NVDA then emits the buffer's initial browse-caret line in
    # the same focus event. That line is navigation initialization, not a second
    # keyboard-focus change, and previously replaced the accurate document
    # candidate (e.g. Firefox spoke the page's first heading after restore).
    # Keep the document's own focus report unless a real child gainFocus event
    # updates ``last_focus_obj`` to an interactive control.
    if focus_context and focus_obj is not None:
        try:
            role = getattr(focus_obj, "role", None)
            enum = getattr(controlTypes, "Role", None)
            document_role = getattr(enum, "DOCUMENT", None) if enum is not None else None
            focus_is_document = document_role is not None and role == document_role
        except Exception:
            focus_is_document = False
        if focus_is_document:
            strings = [value.casefold() for value in _plain_strings(candidate)]
            has_document_marker = "document" in strings
            joined = " " + " ".join(strings)
            has_control_marker = any(
                marker in joined
                for marker in (
                    " edit", " button", " link", " terminal", " list item",
                    " tree item", " combo box", " check box", " checkbox",
                    " radio button", " tab", " menu item", " slider",
                    " spin button", " gridcell", " text field", " multi line",
                )
            )
            if not has_document_marker and not has_control_marker:
                log.info(
                    "Suppressed browser initial browse-caret candidate during "
                    "deterministic restore: hwnd=%s speech=%r",
                    foreground_hwnd,
                    _plain_strings(candidate),
                )
                return True

    # Suppress every target speech request while collecting. We only release
    # the chosen focused-control sequence once.
    if score <= 0:
        return True

    current_score = int(state.get("candidate_score", 0) or 0)
    if score >= current_score:
        state["candidate_sequence"] = list(candidate)
        state["candidate_score"] = score
        state["candidate_at"] = now
        state["candidate_source"] = (
            "native gainFocus caret line"
            if line_normalized
            else (
                "native gainFocus speech"
                if focus_context
                else "native target speech"
            )
        )
        log.info(
            "Captured deterministic restore candidate: hwnd=%s score=%s source=%s speech=%r",
            foreground_hwnd,
            score,
            state["candidate_source"],
            _plain_strings(candidate),
        )
        # Strong, named/control speech gets a short stability window so a later
        # duplicate/child focus event can replace it. Generic document/application
        # speech waits for the hard deadline unless a better candidate arrives.
        if score >= 4:
            _schedule_deterministic_restore_delivery(state)
    return True


def _deterministic_restore_replay_focus(generation):
    if _foreground_application_owns_focus_speech():
        _yield_application_focus_speech()
        return False
    state = _deterministic_restore_state
    if (
        not state
        or state.get("phase") != "capturing"
        or int(state.get("generation", 0)) != int(generation)
    ):
        return
    if int(state.get("candidate_score", 0) or 0) >= 4:
        return
    try:
        foreground_hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground_hwnd = 0
    if foreground_hwnd != int(state.get("hwnd", 0) or 0):
        return

    obj = None
    source = "unavailable"

    # api.getFocusObject() can still point at MiniTray's off-screen bridge.
    # Ask Windows/NVDA for the real current OS focus first. This is O(1) and
    # does not enumerate an accessibility subtree.
    try:
        obj, source = _get_real_focus_object()
        obj, chain_source = _descend_minitray_restore_focus_chain(
            obj,
            foreground_hwnd,
        )
        if chain_source:
            source = "%s -> %s" % (source, chain_source)
    except Exception:
        obj = None
        source = "OS focus failed"

    try:
        root_hwnd = int(_root_window_handle(obj) or 0) if obj is not None else 0
    except Exception:
        root_hwnd = 0

    # If Windows still exposes only a broad pane/frame, ask that window's own
    # provider roots for their direct focus chain.  This can cross an MSAA
    # non-zero child proxy using accFocus, but never enumerates descendants.
    if obj is None or root_hwnd != foreground_hwnd or _generic_focus_is_container_only(obj):
        try:
            chained, chained_source = _get_minitray_window_focus_chain(
                foreground_hwnd
            )
        except Exception:
            chained, chained_source = None, "unavailable"
        if chained is not None:
            obj = chained
            source = chained_source
            try:
                root_hwnd = int(_root_window_handle(obj) or 0)
            except Exception:
                root_hwnd = 0

    # Chromium/Edge may keep MSAA focus on BrowserRootView while the active web
    # document is hosted by a native Chrome_RenderWidgetHostHWND child. Resolve
    # that single native content host before considering broader cached/UIA
    # sources. Native HWND enumeration is bounded to this top-level window and
    # does not walk the accessibility tree.
    if obj is None or root_hwnd != foreground_hwnd or _generic_focus_is_container_only(obj):
        try:
            hosted, hosted_source = _get_minitray_native_content_host_focus(
                foreground_hwnd
            )
        except Exception:
            hosted, hosted_source = None, "unavailable"
        if hosted is not None:
            obj = hosted
            source = hosted_source
            try:
                root_hwnd = int(_root_window_handle(obj) or 0)
            except Exception:
                root_hwnd = 0

    # Providers such as Chromium/WebView can publish their true focused child
    # slightly later than the Win32 foreground transition. Fall back to the
    # existing bounded resolver (OS focus, last queued focus, UIA focus,
    # GUI-thread focus, activeChild). It never performs descendant BFS.
    if obj is None or root_hwnd != foreground_hwnd or _generic_focus_is_container_only(obj):
        try:
            resolved, resolved_source = _resolve_restore_focus_object(foreground_hwnd)
        except Exception:
            resolved, resolved_source = None, "unavailable"
        if resolved is not None:
            obj = resolved
            source = resolved_source
            try:
                root_hwnd = int(_root_window_handle(obj) or 0)
            except Exception:
                root_hwnd = 0

    if obj is None or root_hwnd != foreground_hwnd:
        log.info(
            "Deterministic restore focus replay unavailable: hwnd=%s focusRoot=%s source=%s",
            foreground_hwnd,
            root_hwnd,
            source,
        )
        return

    _capture_deterministic_restore_browser_hierarchy(
        state,
        source="restore focus replay",
    )

    state["replay_requested"] = int(state.get("replay_requested", 0) or 0) + 1
    state["last_focus_obj"] = obj
    state["last_focus_source"] = source
    eventHandler.queueEvent("gainFocus", obj)
    log.info(
        "Queued native gainFocus replay for deterministic restore: hwnd=%s source=%s focus=%s",
        foreground_hwnd,
        source,
        _focus_object_summary(obj),
    )


def _cached_deterministic_restore_focus(state):
    hwnd = int(state.get("hwnd", 0) or 0)
    rec = _last_usable_focus_by_window.get(hwnd)
    if not rec:
        return []
    try:
        expected_pid = int(state.get("pid", 0) or 0)
        cached_pid = int(rec.get("pid", 0) or 0)
        if expected_pid and cached_pid and expected_pid != cached_pid:
            return []
        sequence = list(rec.get("sequence", []) or [])
        if not _focus_sequence_is_meaningful(sequence):
            return []

        # Never replay an old persisted whole-document multiline edit value.
        # Runtime cache entries can still be normalized using their live object;
        # disk-loaded entries intentionally fall through rather than reading an
        # entire editor document aloud.
        if _native_multiline_edit_needs_caret_line(sequence):
            cached_obj = rec.get("obj")
            if cached_obj is None:
                return []
            sequence, _normalized = _normalize_multiline_edit_to_caret_line(
                sequence,
                cached_obj,
            )
        return sequence
    except Exception:
        return []


def _deliver_deterministic_restore_if_stable(generation, candidate_generation=None):
    if _foreground_application_owns_focus_speech():
        _yield_application_focus_speech()
        return False
    state = _deterministic_restore_state
    if (
        not state
        or state.get("phase") != "capturing"
        or int(state.get("generation", 0)) != int(generation)
    ):
        return
    if (
        candidate_generation is not None
        and int(state.get("candidate_generation", 0)) != int(candidate_generation)
    ):
        return

    now = time.monotonic()
    hard = now >= float(state.get("hard_at", 0.0) or 0.0)

    # Chromium can finish building its virtual buffer between the last replay
    # probe and this callback. Sample it once more before deciding that
    # ``document`` is the only available focus presentation.
    hierarchy_generation_before = int(state.get("candidate_generation", 0) or 0)
    _capture_deterministic_restore_browser_hierarchy(
        state,
        source="delivery-time browse caret",
    )
    # A newly discovered hierarchy schedules its own settle callback. Do not
    # commit the first snapshot from this older callback.
    if int(state.get("candidate_generation", 0) or 0) != hierarchy_generation_before:
        return

    candidate = _freeze_focus_speech_sequence(
        list(state.get("candidate_sequence", []) or [])
    )
    score = int(state.get("candidate_score", 0) or 0)
    browser_hierarchy = _freeze_focus_speech_sequence(
        list(state.get("browser_hierarchy_sequence", []) or [])
    )

    # A real named/control gainFocus candidate remains authoritative. If the
    # best native candidate is only WINDOW/DOCUMENT, use the complete bounded
    # browse-caret ancestry instead.
    if browser_hierarchy and score < 4:
        if not hard:
            hierarchy_at = float(state.get("browser_hierarchy_at", 0.0) or 0.0)
            stable_until = hierarchy_at + FOCUS_HIERARCHY_NATIVE_TREE_STABLE_MS / 1000.0
            if now < stable_until:
                _schedule_deterministic_restore_delivery(
                    state,
                    delay_ms=max(1, int((stable_until - now) * 1000)),
                )
                return
        candidate = browser_hierarchy
        state["candidate_source"] = state.get("browser_hierarchy_source") or "browse-caret hierarchy"
        score = 4

    if not hard and score < 4:
        return

    if not candidate:
        candidate = _cached_deterministic_restore_focus(state)
        if candidate:
            state["candidate_source"] = "persistent per-window focus cache"

    title = (state.get("title", "") or "").strip()
    if not title:
        title = _window_text(int(state.get("hwnd", 0) or 0)).strip()
        state["title"] = title

    speech_sequence = []
    spoken_prefix = (state.get("spoken_prefix", "") or "").strip()
    if spoken_prefix and title:
        speech_sequence.append("%s. %s" % (spoken_prefix.rstrip(". "), title))
    elif spoken_prefix:
        speech_sequence.append(spoken_prefix)
    elif title:
        speech_sequence.append(title)
    if candidate:
        if speech_sequence:
            speech_sequence.append(
                BreakCommand(time=DETERMINISTIC_RESTORE_FOCUS_GAP_MS)
            )
        speech_sequence.extend(candidate)

    if not speech_sequence:
        log.warning(
            "Deterministic restore had no title or focus speech: hwnd=%s",
            state.get("hwnd", 0),
        )
        _finish_deterministic_restore(
            int(state.get("generation", 0)),
            "empty result",
        )
        return

    _stop_active_say_all("deterministic restore delivery")
    state["phase"] = "delivered"
    state["delivered_at"] = now

    # Do not release the restore guard on a fixed short timer. The synthesizer
    # may still be speaking the title/focus sequence when a delayed notification
    # area focus event arrives (for example the Network button after Windows+B).
    # Estimate the complete utterance, then add a bounded safety tail. Real user
    # input releases this protection immediately in _recordInputGesture.
    estimated_speech_ms = _estimate_minitray_speech_ms(speech_sequence)
    post_guard_ms = int(
        min(
            MINITRAY_QUEUE_MAX_SPEECH_MS + DETERMINISTIC_RESTORE_POST_SAFETY_MS,
            estimated_speech_ms + DETERMINISTIC_RESTORE_POST_SAFETY_MS,
        )
    )
    state["post_guard_ms"] = post_guard_ms
    state["post_suppress_until"] = now + post_guard_ms / 1000.0

    try:
        _orig_speak(speech_sequence)
        log.info(
            "Deterministic restore spoken: hwnd=%s gapMs=%s guardMs=%s source=%s speech=%r",
            state.get("hwnd", 0),
            DETERMINISTIC_RESTORE_FOCUS_GAP_MS if speech_sequence and candidate else 0,
            post_guard_ms,
            state.get("candidate_source", "title only"),
            _plain_strings(speech_sequence),
        )
    except Exception:
        log.exception("Unable to speak deterministic restore sequence")

    core.callLater(
        post_guard_ms,
        _finish_deterministic_restore,
        int(state.get("generation", 0)),
        "estimated speech guard elapsed",
    )


def _deterministic_restore_hard_deadline(generation):
    state = _deterministic_restore_state
    if (
        not state
        or state.get("phase") != "capturing"
        or int(state.get("generation", 0)) != int(generation)
    ):
        return
    # Force the hard-deadline path even if callLater fires a few milliseconds
    # early relative to the monotonic deadline.
    state["hard_at"] = 0.0
    _deliver_deterministic_restore_if_stable(
        generation,
        state.get("candidate_generation", 0),
    )


def _finish_deterministic_restore(generation, reason):
    global _deterministic_restore_state
    state = _deterministic_restore_state
    if not state or int(state.get("generation", 0)) != int(generation):
        return
    token = int(state.get("guard_token", 0) or 0)
    if token:
        _release_browser_restore_guard(token, reason)
    _arm_minitray_tray_focus_post_guard(state.get("hwnd", 0))
    state["phase"] = "done"
    log.info(
        "Native Alt+Tab-parity MiniTray restore ended: hwnd=%s reason=%s",
        state.get("hwnd", 0),
        reason,
    )
    _deterministic_restore_state = None


def _arm_native_restore_handoff(target_hwnd, target_pid, spoken_prefix=""):
    """Arm an Alt+Tab-parity native focus handoff for MiniTray restore.

    The restored title is spoken exactly once. NVDA's real foreground/gainFocus
    pipeline then owns the focus announcement; only an exact repeated leading
    title (and its WINDOW role) is stripped. No hierarchy/candidate reconstruction
    is used for delivered restore speech.
    """
    global _native_restore_target_hwnd
    global _native_restore_target_pid
    global _native_restore_until
    global _quiet_until
    global _deterministic_restore_generation
    global _deterministic_restore_state

    _cancel_minitray_speech_for_user_input("deterministic MiniTray restore")
    _quiet_until = 0.0
    _clear_native_restore_passthrough()

    if _deterministic_restore_state:
        _finish_deterministic_restore(
            int(_deterministic_restore_state.get("generation", 0)),
            "superseded by newer restore",
        )

    target_hwnd = int(target_hwnd or 0)
    target_pid = int(target_pid or 0)
    _deterministic_restore_generation += 1
    generation = _deterministic_restore_generation
    now = time.monotonic()
    title = _window_text(target_hwnd)

    state = {
        "generation": generation,
        "hwnd": target_hwnd,
        "target_hwnd": target_hwnd,
        "pid": target_pid,
        "title": title,
        "spoken_prefix": (spoken_prefix or "").strip(),
        "phase": "capturing",
        "armed_at": now,
        "foreground_seen": False,
        "title_spoken": False,
        "title_spoken_at": 0.0,
        "title_text": title,
        "native_focus_passthrough": True,
        "native_focus_seen": False,
        "native_focus_serial": 0,
        "native_focus_idle_until": 0.0,
        "native_recent_focus_speech": [],
        "native_focus_event_serial": 0,
        "native_focus_object_key": None,
        "native_focus_event_at": 0.0,
        "native_title_prefix_strip_count": 0,
        "trigger_ctrl_guard_active": bool(_control_key_is_down()),
        "trigger_ctrl_released_at": 0.0,
        "suppressed_trigger_ctrl_cancel": 0,
        "terminal_placeholder_sequence": None,
        "terminal_placeholder_args": (),
        "terminal_placeholder_kwargs": {},
        "terminal_placeholder_token": 0,
        "native_structural_focus_pending": False,
        "native_structural_focus_obj": None,
        "native_structural_held_speech": None,
        "native_structural_hold_token": 0,
        "focus_event_depth": 0,
        "focus_tail_until": 0.0,
        "candidate_sequence": [],
        "candidate_score": 0,
        "candidate_generation": 0,
        "candidate_source": "",
        "browser_hierarchy_sequence": [],
        "browser_hierarchy_at": 0.0,
        "browser_hierarchy_source": "",
        "hard_at": now + DETERMINISTIC_RESTORE_HARD_MS / 1000.0,
        "expires_at": now + NATIVE_RESTORE_HANDOFF_MS / 1000.0,
        "guard_token": generation,
        "replay_requested": 0,
        "last_focus_obj": None,
        "last_focus_source": "",
    }
    _deterministic_restore_state = state

    _arm_minitray_menu_mask_guard(state)
    _native_restore_target_hwnd = target_hwnd
    _native_restore_target_pid = target_pid
    _native_restore_until = state["expires_at"]

    if state.get("trigger_ctrl_guard_active"):
        log.info(
            "MiniTray restore armed while Ctrl is still held; protecting the "
            "new title/focus speech until that triggering Ctrl is released: "
            "generation=%s hwnd=%s",
            generation,
            target_hwnd,
        )
        core.callLater(
            MINITRAY_TRIGGER_CTRL_RELEASE_POLL_MS,
            _minitray_poll_trigger_ctrl_release,
            generation,
        )

    # Disable browser/WebView automatic page reading before foreground changes.
    _activate_browser_restore_guard(generation, target_hwnd)
    _stop_active_say_all("deterministic MiniTray restore arm")

    # Some tray-menu compatibility commands arrive after Windows has already
    # activated the restored target. Claim that case immediately so it receives
    # exactly the same title-then-native-focus presentation as keyboard restore.
    try:
        current_foreground = int(winUser.getForegroundWindow() or 0)
    except Exception:
        current_foreground = 0
    if current_foreground == target_hwnd:
        state["foreground_seen"] = True
        _minitray_native_restore_speak_title(state, "restore armed on existing foreground")

    core.callLater(
        DETERMINISTIC_RESTORE_REPLAY_MS,
        _minitray_native_restore_replay_focus,
        generation,
    )
    core.callLater(
        DETERMINISTIC_RESTORE_SECOND_REPLAY_MS,
        _minitray_native_restore_replay_focus,
        generation,
    )
    core.callLater(
        DETERMINISTIC_RESTORE_THIRD_REPLAY_MS,
        _minitray_native_restore_replay_focus,
        generation,
    )
    core.callLater(
        DETERMINISTIC_RESTORE_HARD_MS,
        _minitray_native_restore_hard_deadline,
        generation,
    )

    log.info(
        "Armed native Alt+Tab-parity MiniTray restore: hwnd=%s pid=%s title=%r prefix=%r hardMs=%s idleMs=%s",
        target_hwnd,
        target_pid,
        title,
        state.get("spoken_prefix", ""),
        DETERMINISTIC_RESTORE_HARD_MS,
        ALT_TAB_NATIVE_FOCUS_IDLE_MS,
    )






def _consume_native_restore_handoff(hwnd):
    """True once for the exact foreground HWND MiniTray asked NVDA to leave native."""
    global _native_restore_target_hwnd
    global _native_restore_target_pid
    global _native_restore_until

    now = time.monotonic()
    if not _native_restore_until or now >= _native_restore_until:
        if _native_restore_until:
            log.info(
                "Expired native MiniTray restore handoff: hwnd=%s pid=%s",
                _native_restore_target_hwnd,
                _native_restore_target_pid,
            )
        _clear_native_restore_handoff()
        return False

    hwnd = int(hwnd or 0)
    if not hwnd or hwnd != _native_restore_target_hwnd:
        return False

    expected_pid = int(_native_restore_target_pid or 0)
    actual_pid = int(_window_process_id(hwnd) or 0)
    if expected_pid and actual_pid and expected_pid != actual_pid:
        log.info(
            "Rejected native MiniTray restore handoff PID mismatch: hwnd=%s expectedPid=%s actualPid=%s",
            hwnd,
            expected_pid,
            actual_pid,
        )
        _clear_native_restore_handoff()
        return False

    state = _deterministic_restore_state_for_hwnd(hwnd)
    if state is not None:
        state["foreground_seen"] = True
        if not state.get("title"):
            try:
                state["title"] = _window_text(hwnd)
            except Exception:
                pass
    _clear_native_restore_handoff()
    return True


def _parse_restore_final(text):
    """Return (quiet tail, HWND, PID, spoken text), or None.

    Restore-all deliberately uses a plain speech sequence with no
    CallbackCommand. Some dual-voice synthesizers accept the callback command
    but never execute it, and can truncate the surrounding utterance.
    """
    if not text or not text.startswith(RESTORE_FINAL_PREFIX):
        return None
    payload = text[len(RESTORE_FINAL_PREFIX):]
    if payload.endswith(CLOSE_CHAR):
        payload = payload[:-1]
    try:
        tail_text, hwnd_text, pid_text, spoken_text = payload.split(":", 3)
        tail_ms = max(0, min(int(tail_text), MAX_QUIET_MS))
        return tail_ms, int(hwnd_text), int(pid_text), spoken_text
    except (TypeError, ValueError):
        return None


def _prepare_restore_final_focus(target_hwnd, target_pid):
    """Synchronize the restored focus target without speaking it.

    MiniTray still needs to repair NVDA's foreground/focus cache for restored
    windows (especially Explorer and terminals), but focused-control speech is
    now intentionally left to NVDA's native event handling.
    """
    obj, source, is_terminal = _choose_generic_restored_focus(
        target_hwnd,
        target_pid,
    )
    if is_terminal:
        terminal_obj, score, visited = _find_terminal_text_object(target_hwnd)
        if terminal_obj is None or score < 300:
            return False, [], "terminal unavailable"
        if not _install_terminal_focus_object(
            target_hwnd,
            target_pid,
            terminal_obj,
            reason=(
                "restore focus synchronization; "
                f"score={score}; visited={visited}"
            ),
            run_gain_focus=False,
        ):
            return False, [], "terminal installation failed"
        _saved_focus_objects.pop((target_hwnd, target_pid), None)
        log.info(
            "MiniTray synchronized restored terminal focus without custom speech: "
            "hwnd=%s pid=%s score=%s visited=%s",
            target_hwnd,
            target_pid,
            score,
            visited,
        )
        return True, [], "terminal focus"

    if obj is None:
        return False, [], "no focus object"

    _set_nvda_foreground_from_focus(obj, target_hwnd)
    api.setFocusObject(obj)
    _saved_focus_objects.pop((target_hwnd, target_pid), None)

    log.info(
        "MiniTray synchronized restored focus without custom speech: "
        "hwnd=%s pid=%s source=%s object=%s",
        target_hwnd,
        target_pid,
        source,
        _focus_object_summary(obj),
    )
    return True, [], source



def _deliver_restore_final_announcement(
    serial,
    tail_ms,
    target_hwnd,
    target_pid,
    spoken_text,
    attempt=0,
):
    """Synchronize focus quietly, then speak only the restore message/title."""
    global _quiet_until

    if serial != _restore_final_announcement_serial:
        return

    if tail_ms:
        _quiet_until = time.monotonic() + tail_ms / 1000.0

    foreground_hwnd = int(winUser.getForegroundWindow() or 0)
    focus_sequence = []
    if foreground_hwnd != target_hwnd:
        if attempt < RESTORE_FINAL_MAX_ATTEMPTS:
            core.callLater(
                SAVED_FOCUS_RETRY_MS,
                _deliver_restore_final_announcement,
                serial,
                tail_ms,
                target_hwnd,
                target_pid,
                spoken_text,
                attempt + 1,
            )
            return
        log.warning(
            "MiniTray restore-all summary foreground mismatch: "
            "expected=%s actual=%s",
            target_hwnd,
            foreground_hwnd,
        )
    else:
        try:
            prepared, focus_sequence, focus_source = _prepare_restore_final_focus(
                target_hwnd,
                target_pid,
            )
        except Exception:
            prepared, focus_sequence, focus_source = False, [], "exception"
            log.exception(
                "MiniTray restore-all focus preparation failed: "
                "hwnd=%s pid=%s",
                target_hwnd,
                target_pid,
            )
        if not prepared and attempt < RESTORE_FINAL_MAX_ATTEMPTS:
            core.callLater(
                SAVED_FOCUS_RETRY_MS,
                _deliver_restore_final_announcement,
                serial,
                tail_ms,
                target_hwnd,
                target_pid,
                spoken_text,
                attempt + 1,
            )
            return

    core.callLater(
        RESTORE_FINAL_ANNOUNCE_DELAY_MS,
        _speak_restore_final_plain,
        serial,
        spoken_text,
        focus_sequence,
    )


def _speak_restore_final_plain(serial, spoken_text, focus_sequence):
    if serial != _restore_final_announcement_serial:
        return
    try:
        _orig_speak([spoken_text])
        log.info(
            "MiniTray spoke restore message/title only; native focus left intact: "
            "text=%r",
            spoken_text,
        )
    except Exception:
        log.exception("Unable to speak MiniTray restore result")


def _parse_final_focus(text):
    """Return (MiniTray HWND, token, spoken text), or None."""
    if not text or not text.startswith(FINAL_FOCUS_PREFIX):
        return None
    payload = text[len(FINAL_FOCUS_PREFIX):]
    if payload.endswith(CLOSE_CHAR):
        payload = payload[:-1]
    try:
        hwnd_text, token_text, spoken_text = payload.split(":", 2)
        return int(hwnd_text), int(token_text), spoken_text
    except (TypeError, ValueError):
        return None


def _parse_report_line(text):
    """Return (target top-level HWND, process ID), or None."""
    if not text or not text.startswith(REPORT_LINE_PREFIX):
        return None
    payload = text[len(REPORT_LINE_PREFIX):]
    if payload.endswith(CLOSE_CHAR):
        payload = payload[:-1]
    try:
        hwnd_text, pid_text = payload.split(":", 1)
        return int(hwnd_text), int(pid_text)
    except (TypeError, ValueError):
        return None


def _parse_focus_cache_command(text, prefix):
    """Return (target top-level HWND, process ID), or None."""
    if not text or not text.startswith(prefix):
        return None
    payload = text[len(prefix):]
    if payload.endswith(CLOSE_CHAR):
        payload = payload[:-1]
    try:
        hwnd_text, pid_text = payload.split(":", 1)
        return int(hwnd_text), int(pid_text)
    except (TypeError, ValueError):
        return None


def _remember_current_focus(target_hwnd, target_pid):
    """Cache NVDA's exact focused object before MiniTray hides its window."""
    try:
        foreground_hwnd = int(winUser.getForegroundWindow() or 0)
        obj = api.getFocusObject()
        if obj is None:
            log.warning(
                "MiniTray could not cache NVDA focus: no focused object; hwnd=%s pid=%s",
                target_hwnd,
                target_pid,
            )
            return
        if foreground_hwnd and foreground_hwnd != target_hwnd:
            # MiniTray's off-screen focus bridge may already own the foreground
            # by the time the save sentinel reaches NVDA. If NVDA's focused
            # object still belongs to the requested window, it is exactly the
            # pre-hide control we want and is safe to cache.
            if not _focus_belongs_to_window(obj, target_hwnd):
                log.warning(
                    "MiniTray did not cache NVDA focus: foreground mismatch; "
                    "expected=%s actual=%s object=%r",
                    target_hwnd,
                    foreground_hwnd,
                    obj,
                )
                return

        key = (target_hwnd, target_pid)
        _recovered_terminal_objects.pop(target_hwnd, None)
        _recovered_generic_focus_objects.pop(target_hwnd, None)
        _saved_focus_objects[key] = obj
        _remember_usable_focus_object(obj, source="pre-hide")
        while len(_saved_focus_objects) > SAVED_FOCUS_CACHE_LIMIT:
            oldest_key = next(iter(_saved_focus_objects))
            _saved_focus_objects.pop(oldest_key, None)

        log.info(
            "MiniTray cached NVDA focus before hide: hwnd=%s pid=%s "
            "objectPid=%s object=%s role=%s",
            target_hwnd,
            target_pid,
            _object_process_id(obj),
            type(obj).__name__,
            getattr(obj, "role", None),
        )
    except Exception:
        log.exception(
            "Unable to cache MiniTray NVDA focus: hwnd=%s pid=%s",
            target_hwnd,
            target_pid,
        )


def _focus_object_summary(obj):
    """Return compact diagnostics for a candidate focus object."""
    if obj is None:
        return "None"
    try:
        role = getattr(obj, "role", None)
        role_name = getattr(role, "name", str(role))
    except Exception:
        role_name = "?"
    try:
        hwnd = int(getattr(obj, "windowHandle", 0) or 0)
    except Exception:
        hwnd = 0
    try:
        class_name = getattr(obj, "windowClassName", "") or ""
    except Exception:
        class_name = ""
    try:
        name = (getattr(obj, "name", "") or "").replace("\r", " ").replace("\n", " ")
    except Exception:
        name = ""
    return (
        f"{type(obj).__name__}(role={role_name}, hwnd={hwnd}, "
        f"root={_root_window_handle(obj)}, pid={_object_process_id(obj)}, "
        f"class={class_name!r}, name={name[:80]!r})"
    )


def _descend_to_real_focus(obj):
    """Follow focusRedirect/activeChild to the deepest real focused object.

    Windows Terminal can initially expose its frame or hosting pane while the
    terminal TextArea is still becoming available. Descending here avoids
    teaching NVDA that the frame itself is the keyboard focus.
    """
    seen = set()
    current = obj
    for _ in range(12):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))

        redirected = None
        try:
            redirected = getattr(current, "focusRedirect", None)
        except Exception:
            pass
        if redirected is not None and redirected is not current:
            current = redirected
            continue

        active = None
        try:
            active = getattr(current, "activeChild", None)
        except Exception:
            pass
        if active is not None and active is not current:
            current = active
            continue
        break
    return current


def _get_fresh_operating_system_focus():
    """Construct a fresh NVDA object for the current Windows keyboard focus."""
    desktop = api.getDesktopObject()
    if desktop is None:
        return None
    obj = desktop.objectWithFocus()
    return _descend_to_real_focus(obj)


def _get_minitray_msaa_accfocus_child(obj, target_hwnd):
    """Return MSAA's directly focused child for one broad restore object.

    NVDA's normal ``activeChild`` property already calls MSAA ``accFocus`` for
    an IAccessible object whose child ID is 0.  Some providers, however, first
    expose a broad PANE/FRAME as a non-zero child proxy.  ``activeChild`` then
    intentionally stops, even though the underlying IAccessible provider can
    still report a deeper focused child.

    This helper exists only for MiniTray deterministic restore.  It performs
    one direct accFocus query; it never enumerates children or siblings.  The
    wxWidgets gate preserves the main-thread freeze protection added for NVDA's
    Log Viewer and related native wx surfaces.
    """
    if obj is None or not target_hwnd:
        return None
    try:
        if not _focus_belongs_to_window(obj, int(target_hwnd)):
            return None
    except Exception:
        return None

    try:
        if _window_class_name(int(target_hwnd)).startswith("wxwindow"):
            return None
    except Exception:
        return None

    try:
        acc = getattr(obj, "IAccessibleObject", None)
        current_child_id = int(getattr(obj, "IAccessibleChildID", 0) or 0)
    except Exception:
        return None
    if acc is None:
        return None

    try:
        import IAccessibleHandler
        import NVDAObjects.IAccessible as iaObjects

        result = IAccessibleHandler.accFocus(acc)
    except Exception:
        return None
    if not result:
        return None

    try:
        focused_acc, focused_child_id = result
        focused_child_id = int(focused_child_id or 0)
    except Exception:
        return None

    try:
        same_acc = focused_acc is acc or focused_acc == acc
    except Exception:
        same_acc = focused_acc is acc

    # accFocus returning the same provider/child is not progress.
    if same_acc and focused_child_id == current_child_id:
        return None

    try:
        if same_acc:
            child = iaObjects.IAccessible(
                windowHandle=getattr(obj, "windowHandle", None),
                IAccessibleObject=acc,
                IAccessibleChildID=focused_child_id,
                event_windowHandle=getattr(obj, "event_windowHandle", None),
                event_objectID=getattr(obj, "event_objectID", None),
                event_childID=focused_child_id,
            )
        else:
            child = iaObjects.IAccessible(
                IAccessibleObject=focused_acc,
                IAccessibleChildID=focused_child_id,
            )
    except Exception:
        return None

    try:
        if child is None or not _focus_belongs_to_window(child, int(target_hwnd)):
            return None
    except Exception:
        return None
    return child


def _descend_minitray_restore_focus_chain(obj, target_hwnd, max_hops=8):
    """Follow only the provider's direct focus chain for MiniTray restore.

    Order per hop:
      1. NVDA focusRedirect,
      2. NVDA activeChild,
      3. direct MSAA accFocus when a broad container still remains.

    There is no child/next/previous traversal. The bounded chain remains separate
    from ``_descend_to_real_focus`` to preserve the wx Log Viewer main-thread
    freeze guard while resolving MiniTray restore focus.
    """
    target_hwnd = int(target_hwnd or 0)
    current = obj
    steps = []
    seen = set()

    for _ in range(max(1, int(max_hops or 1))):
        if current is None:
            break
        try:
            if not _focus_belongs_to_window(current, target_hwnd):
                break
        except Exception:
            break

        try:
            acc_obj = getattr(current, "IAccessibleObject", None)
            child_id = getattr(current, "IAccessibleChildID", None)
            key = (
                int(getattr(current, "windowHandle", 0) or 0),
                id(acc_obj) if acc_obj is not None else id(current),
                int(child_id) if child_id is not None else -1,
                type(current).__name__,
            )
        except Exception:
            key = (id(current),)
        if key in seen:
            break
        seen.add(key)

        next_obj = None
        try:
            redirected = getattr(current, "focusRedirect", None)
        except Exception:
            redirected = None
        if redirected is not None and redirected is not current:
            try:
                if _focus_belongs_to_window(redirected, target_hwnd):
                    next_obj = redirected
                    steps.append("focusRedirect")
            except Exception:
                pass

        if next_obj is None:
            try:
                active = getattr(current, "activeChild", None)
            except Exception:
                active = None
            if active is not None and active is not current:
                try:
                    if _focus_belongs_to_window(active, target_hwnd):
                        next_obj = active
                        steps.append("activeChild")
                except Exception:
                    pass

        if next_obj is None:
            # If the provider chain is still on a structural container, query
            # the same MSAA provider directly.  Include DOCUMENT/LIST-style
            # containers as well as PANE/FRAME because Chromium can move from
            # a top-level pane to a document child proxy before exposing the
            # actual edit/button/link focus.
            try:
                role = getattr(current, "role", None)
                enum = getattr(controlTypes, "Role", None)
                accfocus_roles = {
                    getattr(enum, name, None)
                    for name in (
                        "WINDOW", "APPLICATION", "FRAME", "PANE",
                        "DOCUMENT", "LIST", "TREEVIEW", "TREE_VIEW",
                        "TABLE", "GRID", "GROUPING",
                    )
                } if enum is not None else set()
                accfocus_roles.discard(None)
                query_accfocus = role in accfocus_roles
            except Exception:
                query_accfocus = False
            if query_accfocus:
                focused = _get_minitray_msaa_accfocus_child(current, target_hwnd)
                if focused is not None and focused is not current:
                    next_obj = focused
                    steps.append("accFocus")

        if next_obj is None:
            break
        current = next_obj

    return current, " -> ".join(steps)


def _get_minitray_window_focus_chain(target_hwnd):
    """Query the target window roots and follow only their direct focus chain."""
    target_hwnd = int(target_hwnd or 0)
    if not target_hwnd:
        return None, "unavailable"
    try:
        import NVDAObjects.IAccessible as iaObjects
    except Exception:
        return None, "unavailable"

    best = None
    best_score = -10000
    best_source = "unavailable"
    for object_id in (winUser.OBJID_CLIENT, winUser.OBJID_WINDOW):
        try:
            root = iaObjects.getNVDAObjectFromEvent(
                target_hwnd,
                object_id,
                winUser.CHILDID_SELF,
            )
        except Exception:
            root = None
        if root is None:
            continue
        deep, chain = _descend_minitray_restore_focus_chain(root, target_hwnd)
        if (
            deep is None
            or not _focus_belongs_to_window(deep, target_hwnd)
            or not _restore_object_is_meaningful(deep)
        ):
            continue
        score = _restore_candidate_score(deep, target_hwnd, 2700)
        if score > best_score:
            best = deep
            best_score = score
            best_source = "window focus chain" + (" (%s)" % chain if chain else "")
    return best, best_source


def _is_terminal_object(obj):
    if obj is None:
        return False
    try:
        terminal_role = getattr(controlTypes.Role, "TERMINAL", None)
        if terminal_role is not None and obj.role == terminal_role:
            return True
    except Exception:
        pass
    # Compatibility fallback for old/new Windows Terminal provider classes.
    class_names = " ".join(
        cls.__name__.casefold() for cls in type(obj).__mro__
    )
    try:
        window_class = (getattr(obj, "windowClassName", "") or "").casefold()
    except Exception:
        window_class = ""
    return any(token in class_names or token in window_class for token in (
        "terminal",
        "winconsole",
        "cascadia",
        "termcontrol",
        "openconsole",
    ))


def _is_executable_path_window_speech(sequence):
    """Match a transient full executable-path *window title* announcement.

    This is application-independent and intentionally requires NVDA's separate
    ``window`` role item, so an executable path printed inside an editor,
    terminal, log, or document is not suppressed.
    """
    strings = _plain_strings(sequence)
    if not strings:
        return False
    folded = {item.casefold() for item in strings}
    if "window" not in folded:
        return False
    for item in strings:
        candidate = item.strip().strip('"').replace("/", "\\")
        if re.match(
            r"^[A-Za-z]:\\.+\.exe$",
            candidate,
            flags=re.IGNORECASE,
        ):
            return True
    return False


def _restart_terminal_monitoring(obj):
    """Force a clean LiveText baseline for a freshly reacquired terminal."""
    stop_monitoring = getattr(obj, "stopMonitoring", None)
    start_monitoring = getattr(obj, "startMonitoring", None)
    if callable(stop_monitoring):
        try:
            stop_monitoring()
        except Exception:
            log.debugWarning(
                "MiniTray could not stop old terminal monitor",
                exc_info=True,
            )
    if callable(start_monitoring):
        start_monitoring()
    return callable(start_monitoring)


def _safe_automation_id(obj):
    try:
        return (getattr(obj, "UIAAutomationId", "") or "").strip()
    except Exception:
        return ""


def _safe_children(obj):
    """Return child NVDA objects without trusting one accessibility API."""
    out = []
    try:
        children = getattr(obj, "children", None)
        if children:
            out.extend(children)
    except Exception:
        pass
    if out:
        return out

    # Some UIA objects do not expose .children efficiently, but do expose the
    # ordinary firstChild/next chain.
    try:
        child = getattr(obj, "firstChild", None)
        count = 0
        while child is not None and count < 100:
            out.append(child)
            count += 1
            child = getattr(child, "next", None)
    except Exception:
        pass
    return out


def _terminal_candidate_score(obj):
    """Score an object for use as the real Windows Terminal text control."""
    if obj is None:
        return -1
    score = 0
    automation_id = _safe_automation_id(obj).casefold()
    if automation_id == "text area":
        score += 1000
    elif "text area" in automation_id:
        score += 700

    try:
        if obj.role == controlTypes.Role.TERMINAL:
            score += 600
    except Exception:
        pass

    class_text = " ".join(cls.__name__.casefold() for cls in type(obj).__mro__)
    try:
        window_class = (getattr(obj, "windowClassName", "") or "").casefold()
    except Exception:
        window_class = ""
    for token, points in (
        ("winterminaluia", 500),
        ("winconsoleuia", 450),
        ("terminal", 260),
        ("termcontrol", 220),
        ("cascadia", 180),
        ("openconsole", 180),
    ):
        if token in class_text or token in window_class:
            score += points

    if callable(getattr(obj, "makeTextInfo", None)):
        score += 25
    if callable(getattr(obj, "startMonitoring", None)):
        score += 150
    return score


def _find_terminal_text_object(target_hwnd):
    """Find the terminal Text Area below the restored foreground window.

    objectWithFocus frequently returns Windows Terminal's outer pane after a
    hide/show cycle. That pane accepts keyboard input indirectly, but it is not
    NVDA's terminal overlay and therefore receives neither typedCharacter
    routing nor LiveText monitoring. Search the foreground accessibility tree
    explicitly for the UIA element named ``Text Area`` or the strongest
    terminal overlay candidate.
    """
    roots = []
    try:
        roots.append(_get_fresh_operating_system_focus())
    except Exception:
        pass
    try:
        roots.append(api.getForegroundObject())
    except Exception:
        pass
    try:
        desktop = api.getDesktopObject()
        if desktop is not None:
            roots.append(desktop.objectInForeground())
    except Exception:
        pass

    queue = [root for root in roots if root is not None]
    seen = set()
    best = None
    best_score = -1
    visited = 0
    while queue and visited < 350:
        obj = queue.pop(0)
        obj_id = id(obj)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        visited += 1

        root_hwnd = _root_window_handle(obj)
        # Provider-only descendants can expose root=0. A positive mismatch is
        # rejected, but root=0 is allowed while the requested window is the
        # real foreground window.
        if not root_hwnd or root_hwnd == target_hwnd:
            score = _terminal_candidate_score(obj)
            if score > best_score:
                best = obj
                best_score = score
            if score >= 1000:
                return obj, score, visited
            queue.extend(_safe_children(obj))

    return best, best_score, visited


def _install_terminal_focus_object(
    target_hwnd,
    target_pid,
    obj,
    reason,
    run_gain_focus=True,
):
    """Make a terminal object authoritative for NVDA and restart its monitor."""
    if obj is None:
        return False
    try:
        # Set UIA focus when the provider permits it. Keyboard focus already
        # belongs to the window, so failure here is harmless; the important
        # operation is rebuilding NVDA's internal focus object below.
        element = getattr(obj, "UIAElement", None)
        if element is not None:
            try:
                element.setFocus()
            except Exception:
                log.debugWarning(
                    "MiniTray terminal UIA setFocus was unavailable",
                    exc_info=True,
                )

        # NVDA tracks foreground and focused objects separately. Repair the
        # top-level cache first so NVDA+T reports the restored window rather
        # than the desktop's Program Manager object.
        _set_nvda_foreground_from_focus(obj, target_hwnd)

        # api.setFocusObject performs the old object's loseFocus path. Calling
        # event_gainFocus directly afterward avoids duplicate-event filtering
        # while still running Terminal.event_gainFocus -> startMonitoring.
        api.setFocusObject(obj)
        if run_gain_focus:
            try:
                obj.event_gainFocus()
            except Exception:
                log.debugWarning(
                    "MiniTray terminal event_gainFocus failed; using monitor fallback",
                    exc_info=True,
                )

        try:
            obj._queuedChars = []
            obj._hasTab = False
        except Exception:
            pass
        monitoring = _restart_terminal_monitoring(obj)
        _recovered_terminal_objects[target_hwnd] = {
            "pid": target_pid,
            "obj": obj,
            "time": time.monotonic(),
        }
        log.info(
            "MiniTray installed terminal Text Area focus: hwnd=%s pid=%s "
            "reason=%s monitoring=%s object=%s",
            target_hwnd,
            target_pid,
            reason,
            monitoring,
            _focus_object_summary(obj),
        )
        return True
    except Exception:
        log.exception(
            "MiniTray could not install terminal focus object: hwnd=%s pid=%s reason=%s",
            target_hwnd,
            target_pid,
            reason,
        )
        return False


def _repair_terminal_text_area(target_hwnd, target_pid, attempt=0):
    """Locate and install the real terminal Text Area after restoration."""
    try:
        foreground_hwnd = int(winUser.getForegroundWindow() or 0)
        if foreground_hwnd != target_hwnd:
            if attempt < SAVED_FOCUS_MAX_ATTEMPTS:
                core.callLater(
                    SAVED_FOCUS_RETRY_MS,
                    _repair_terminal_text_area,
                    target_hwnd,
                    target_pid,
                    attempt + 1,
                )
            else:
                log.warning(
                    "MiniTray terminal Text Area recovery timed out waiting for foreground: "
                    "expected=%s actual=%s",
                    target_hwnd,
                    foreground_hwnd,
                )
            return

        obj, score, visited = _find_terminal_text_object(target_hwnd)
        if obj is None or score < 300:
            if attempt < SAVED_FOCUS_MAX_ATTEMPTS:
                log.debug(
                    "MiniTray waiting for terminal Text Area: attempt=%s score=%s "
                    "visited=%s candidate=%s",
                    attempt,
                    score,
                    visited,
                    _focus_object_summary(obj),
                )
                core.callLater(
                    SAVED_FOCUS_RETRY_MS,
                    _repair_terminal_text_area,
                    target_hwnd,
                    target_pid,
                    attempt + 1,
                )
            else:
                log.warning(
                    "MiniTray could not find terminal Text Area: hwnd=%s pid=%s "
                    "score=%s visited=%s candidate=%s",
                    target_hwnd,
                    target_pid,
                    score,
                    visited,
                    _focus_object_summary(obj),
                )
            return

        if _install_terminal_focus_object(
            target_hwnd,
            target_pid,
            obj,
            reason=f"restore attempt {attempt}; score={score}; visited={visited}",
        ):
            _saved_focus_objects.pop((target_hwnd, target_pid), None)
            core.callLater(
                850,
                _speak_recovered_terminal_line,
                target_hwnd,
                target_pid,
                0,
            )
    except Exception:
        log.exception(
            "MiniTray terminal Text Area recovery failed: hwnd=%s pid=%s attempt=%s",
            target_hwnd,
            target_pid,
            attempt,
        )


def _speak_recovered_terminal_line(target_hwnd, target_pid, attempt=0):
    """Speak the prompt/current line once terminal focus has been rebuilt."""
    try:
        if int(winUser.getForegroundWindow() or 0) != target_hwnd:
            return
        rec = _recovered_terminal_objects.get(target_hwnd)
        obj = rec.get("obj") if rec else None
        if obj is None:
            return
        text, _text_obj, _position = _line_text_from_object(obj)
        if text:
            _orig_speak([text])
            log.info(
                "MiniTray spoke recovered terminal prompt: hwnd=%s length=%s",
                target_hwnd,
                len(text),
            )
            return
        if attempt < 5:
            core.callLater(
                180,
                _speak_recovered_terminal_line,
                target_hwnd,
                target_pid,
                attempt + 1,
            )
    except Exception:
        if attempt < 5:
            core.callLater(
                180,
                _speak_recovered_terminal_line,
                target_hwnd,
                target_pid,
                attempt + 1,
            )
        else:
            log.exception(
                "MiniTray could not speak recovered terminal prompt: hwnd=%s pid=%s",
                target_hwnd,
                target_pid,
            )




def _generic_focus_is_container_only(obj):
    """True for broad containers that are less useful than a saved child."""
    if obj is None:
        return True
    role = None
    try:
        role = obj.role
    except Exception:
        pass
    enum = getattr(controlTypes, "Role", None)
    if enum is None:
        return False
    container_roles = {
        getattr(enum, name, None)
        for name in ("WINDOW", "APPLICATION", "FRAME", "PANE")
    }
    container_roles.discard(None)
    return role in container_roles


def _focus_belongs_to_window(obj, target_hwnd):
    """Accept provider-only objects with root 0, reject positive mismatches."""
    if obj is None:
        return False
    root_hwnd = _root_window_handle(obj)
    return not root_hwnd or root_hwnd == target_hwnd


def _set_nvda_foreground_from_focus(obj, target_hwnd):
    """Update NVDA's foreground cache from a recovered focused object.

    NVDA tracks the focused child and the foreground top-level object
    separately. MiniTray previously repaired only the former, which allowed
    NVDA+T to keep reporting Program Manager after a restore-all operation.
    Walk upward while objects still belong to the target HWND and store the
    highest matching object as NVDA's foreground object.
    """
    if obj is None:
        return None
    candidate = None
    node = obj
    seen = set()
    try:
        desktop_obj = api.getDesktopObject()
    except Exception:
        desktop_obj = None
    for _ in range(40):
        if node is None or node is desktop_obj or id(node) in seen:
            break
        seen.add(id(node))
        root_hwnd = _root_window_handle(node)
        if root_hwnd and root_hwnd != target_hwnd:
            break
        candidate = node
        try:
            parent = getattr(node, "container", None) or getattr(node, "parent", None)
        except Exception:
            parent = None
        if parent is node:
            break
        node = parent

    if candidate is None:
        candidate = obj
    try:
        api.setForegroundObject(candidate)
        log.info(
            "MiniTray updated NVDA foreground cache: hwnd=%s object=%s",
            target_hwnd,
            _focus_object_summary(candidate),
        )
    except Exception:
        log.exception(
            "MiniTray could not update NVDA foreground cache: hwnd=%s",
            target_hwnd,
        )
    return candidate


def _choose_generic_restored_focus(target_hwnd, target_pid):
    """Choose the best non-terminal focus object after a restore.

    Prefer the fresh operating-system focus. If Windows exposes only a broad
    frame or pane, fall back to the exact NVDA object cached before hiding.
    Classic Win32 and most UIA controls survive hide/show and remain useful;
    stale objects are harmless because installation and reporting are guarded.
    """
    fresh = None
    try:
        fresh = _get_fresh_operating_system_focus()
    except Exception:
        log.debugWarning(
            "MiniTray could not obtain fresh generic focus",
            exc_info=True,
        )

    saved = _saved_focus_objects.get((target_hwnd, target_pid))
    candidates = []
    for obj, source in ((fresh, "operating-system"), (saved, "pre-hide cache")):
        if obj is None or not _focus_belongs_to_window(obj, target_hwnd):
            continue
        if _is_terminal_object(obj):
            return obj, source, True
        candidates.append((obj, source))

    for obj, source in candidates:
        if not _generic_focus_is_container_only(obj):
            return obj, source, False
    if candidates:
        return candidates[0][0], candidates[0][1], False
    return None, "none", False


def _install_generic_focus_object(target_hwnd, target_pid, obj, source):
    """Rebuild NVDA focus for a normal control while restore chatter is quiet."""
    if obj is None:
        return False
    try:
        # Rebuild both of NVDA's caches. The foreground object powers
        # NVDA+T, while the focus object powers control and caret reporting.
        _set_nvda_foreground_from_focus(obj, target_hwnd)
        api.setFocusObject(obj)
        try:
            obj.event_gainFocus()
        except Exception:
            log.debugWarning(
                "MiniTray generic event_gainFocus failed",
                exc_info=True,
            )

        _recovered_generic_focus_objects[target_hwnd] = {
            "pid": target_pid,
            "obj": obj,
            "source": source,
            "time": time.monotonic(),
        }
        _saved_focus_objects.pop((target_hwnd, target_pid), None)
        core.callLater(
            GENERIC_FOCUS_ANNOUNCE_DELAY_MS,
            _speak_recovered_generic_focus,
            target_hwnd,
            target_pid,
            0,
        )
        log.info(
            "MiniTray installed generic restored focus: hwnd=%s pid=%s "
            "source=%s object=%s",
            target_hwnd,
            target_pid,
            source,
            _focus_object_summary(obj),
        )
        return True
    except Exception:
        log.exception(
            "MiniTray could not install generic restored focus: "
            "hwnd=%s pid=%s source=%s",
            target_hwnd,
            target_pid,
            source,
        )
        return False


def _speak_recovered_generic_focus(target_hwnd, target_pid, attempt=0):
    """Speak NVDA's normal focused-control report after the restore title."""
    global _quiet_until
    try:
        if int(winUser.getForegroundWindow() or 0) != target_hwnd:
            return

        rec = _recovered_generic_focus_objects.get(target_hwnd)
        obj = rec.get("obj") if rec else None
        source = rec.get("source", "stored") if rec else "stored"

        # Prefer a newer real focus object if Windows has settled on a deeper
        # control since the initial restore pass.
        try:
            fresh = _get_fresh_operating_system_focus()
        except Exception:
            fresh = None
        if (
            fresh is not None
            and _focus_belongs_to_window(fresh, target_hwnd)
            and not _is_terminal_object(fresh)
            and (
                obj is None
                or (
                    _generic_focus_is_container_only(obj)
                    and not _generic_focus_is_container_only(fresh)
                )
            )
        ):
            obj = fresh
            source = "settled operating-system"

        if obj is None:
            if attempt < 4:
                core.callLater(
                    150,
                    _speak_recovered_generic_focus,
                    target_hwnd,
                    target_pid,
                    attempt + 1,
                )
            return

        # A terminal provider may finish loading after the generic branch was
        # selected. Hand it to the proven terminal repair without speaking a
        # misleading ordinary-control report.
        if _is_terminal_object(obj):
            _recovered_generic_focus_objects.pop(target_hwnd, None)
            _repair_terminal_text_area(target_hwnd, target_pid, 0)
            return

        api.setFocusObject(obj)
        _quiet_until = 0.0

        # Edge/Chromium browse-mode caret lines can move independently of the
        # real keyboard focus. Report the actual resolved focus object instead
        # of sampling the virtual cursor during an explicit restore.
        if _appName(obj) == "msedge":
            prepared, focus_sequence, focus_source = (
                _build_focus_sequence_from_object(obj)
            )
            if prepared and focus_sequence:
                _orig_speak(focus_sequence)
                log.info(
                    "MiniTray spoke restored Edge focused control: hwnd=%s pid=%s "
                    "source=%s focusSource=%s object=%s items=%s",
                    target_hwnd,
                    target_pid,
                    source,
                    focus_source,
                    _focus_object_summary(obj),
                    len(focus_sequence),
                )
                return

        obj.reportFocus()
        log.info(
            "MiniTray spoke restored focused control: hwnd=%s pid=%s "
            "source=%s object=%s",
            target_hwnd,
            target_pid,
            source,
            _focus_object_summary(obj),
        )
    except Exception:
        if attempt < 4:
            core.callLater(
                150,
                _speak_recovered_generic_focus,
                target_hwnd,
                target_pid,
                attempt + 1,
            )
        else:
            log.exception(
                "MiniTray could not speak restored focused control: "
                "hwnd=%s pid=%s",
                target_hwnd,
                target_pid,
            )


def _restore_cached_focus(target_hwnd, target_pid, attempt=0):
    """Recover terminal monitoring or report a normal restored control."""
    try:
        foreground_hwnd = int(winUser.getForegroundWindow() or 0)
        if foreground_hwnd != target_hwnd:
            if attempt < GENERIC_FOCUS_MAX_ATTEMPTS:
                core.callLater(
                    GENERIC_FOCUS_RETRY_MS,
                    _restore_cached_focus,
                    target_hwnd,
                    target_pid,
                    attempt + 1,
                )
            else:
                log.warning(
                    "MiniTray restored-focus recovery timed out waiting for "
                    "foreground: expected=%s actual=%s",
                    target_hwnd,
                    foreground_hwnd,
                )
            return

        obj, source, is_terminal = _choose_generic_restored_focus(
            target_hwnd,
            target_pid,
        )
        if is_terminal:
            _repair_terminal_text_area(target_hwnd, target_pid, attempt)
            return

        if obj is None:
            if attempt < GENERIC_FOCUS_MAX_ATTEMPTS:
                core.callLater(
                    GENERIC_FOCUS_RETRY_MS,
                    _restore_cached_focus,
                    target_hwnd,
                    target_pid,
                    attempt + 1,
                )
            else:
                log.warning(
                    "MiniTray could not resolve restored focused control: "
                    "hwnd=%s pid=%s",
                    target_hwnd,
                    target_pid,
                )
            return

        _install_generic_focus_object(
            target_hwnd,
            target_pid,
            obj,
            source,
        )
    except Exception:
        log.exception(
            "MiniTray restored-focus recovery failed: hwnd=%s pid=%s attempt=%s",
            target_hwnd,
            target_pid,
            attempt,
        )


def _object_process_id(obj):
    app_module = getattr(obj, "appModule", None) if obj is not None else None
    return getattr(app_module, "processID", 0) if app_module is not None else 0


def _root_window_handle(obj):
    """Return the real top-level HWND containing an NVDA object, if known."""
    try:
        hwnd = int(getattr(obj, "windowHandle", 0) or 0)
    except (TypeError, ValueError):
        hwnd = 0
    if not hwnd:
        return 0
    try:
        # GA_ROOT = 2. Some UIA objects expose a child/provider HWND rather
        # than the foreground top-level window.
        return int(ctypes.windll.user32.GetAncestor(hwnd, 2) or hwnd)
    except Exception:
        return hwnd


def _get_minitray_native_content_host_focus(target_hwnd):
    """Resolve focus from a Chromium/WebView render-host HWND without UIA walking.

    Chrome/Edge can leave Win32/MSAA focus on the top-level BrowserRootView PANE
    even while the active web document lives in a descendant
    ``Chrome_RenderWidgetHostHWND``. ``accFocus`` on BrowserRootView then simply
    returns that same pane. For MiniTray restore only, enumerate *native HWNDs*
    below the already-known top-level window, choose the largest visible render
    host, construct exactly its OBJID_CLIENT object, and follow only the bounded
    provider focus chain from there.

    This is Win32 window enumeration, not accessibility-tree enumeration. It
    never calls ``children``, ``next``, ``previous`` or a UIA ancestry walk, and
    therefore stays separate from the wx Log Viewer code path.
    """
    target_hwnd = int(target_hwnd or 0)
    if not target_hwnd:
        return None, "unavailable"

    try:
        if _window_class_name(target_hwnd).startswith("wxwindow"):
            return None, "unavailable"
    except Exception:
        return None, "unavailable"

    user32 = ctypes.windll.user32
    candidates = []
    callback_type = ctypes.WINFUNCTYPE(
        ctypes.c_bool,
        ctypes.c_void_p,
        ctypes.c_void_p,
    )

    @callback_type
    def _enum_child(hwnd, lparam):
        try:
            hwnd = int(hwnd or 0)
            if not hwnd:
                return True
            class_buf = ctypes.create_unicode_buffer(256)
            if not user32.GetClassNameW(hwnd, class_buf, len(class_buf)):
                return True
            class_name = class_buf.value
            if class_name not in {
                "Chrome_RenderWidgetHostHWND",
                "Chrome_RenderWidgetHostHWND1",
            }:
                return True

            rect = wintypes.RECT()
            width = height = 0
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                width = max(0, int(rect.right - rect.left))
                height = max(0, int(rect.bottom - rect.top))
            visible = bool(user32.IsWindowVisible(hwnd))
            # Prefer the visible, largest render host. An inactive tab or helper
            # renderer may still own an HWND but normally has a zero/tiny rect.
            candidates.append((1 if visible else 0, width * height, hwnd))
        except Exception:
            pass
        return True

    try:
        user32.EnumChildWindows(target_hwnd, _enum_child, 0)
    except Exception:
        return None, "unavailable"
    if not candidates:
        return None, "unavailable"

    try:
        import NVDAObjects.IAccessible as iaObjects
    except Exception:
        return None, "unavailable"

    for _visible, _area, host_hwnd in sorted(candidates, reverse=True):
        try:
            obj = iaObjects.getNVDAObjectFromEvent(
                int(host_hwnd),
                winUser.OBJID_CLIENT,
                winUser.CHILDID_SELF,
            )
        except Exception:
            obj = None
        if obj is None:
            continue
        try:
            if not _focus_belongs_to_window(obj, target_hwnd):
                continue
        except Exception:
            continue

        deep, chain = _descend_minitray_restore_focus_chain(obj, target_hwnd)
        if deep is None:
            continue
        try:
            if not _focus_belongs_to_window(deep, target_hwnd):
                continue
        except Exception:
            continue
        if not _restore_object_is_meaningful(deep):
            continue
        source = "native render host"
        if chain:
            source += " -> " + chain
        return deep, source

    return None, "unavailable"


def _get_real_focus_object():
    """Fetch the operating system focus instead of NVDA's possibly stale cache.

    api.getFocusObject() returns globalVars.focusObject, which is updated only
    after NVDA processes a focus event. Restoring a window can return to the
    same logical UIA object without producing a new event, leaving that cache
    on MiniTray's focus bridge. NVDAObject.objectWithFocus() resolves the real
    current OS focus directly.
    """
    try:
        desktop = api.getDesktopObject()
        obj = desktop.objectWithFocus() if desktop is not None else None
        if obj is not None:
            return obj, "operating-system"
    except Exception:
        log.debugWarning("Unable to resolve real OS focus for MiniTray", exc_info=True)
    return api.getFocusObject(), "NVDA-cache"


def _line_text_from_object(obj):
    """Return the caret line for an object, with terminal-oriented fallbacks."""
    tree_interceptor = getattr(obj, "treeInterceptor", None)
    text_obj = obj
    if (
        isinstance(tree_interceptor, treeInterceptorHandler.DocumentTreeInterceptor)
        and not tree_interceptor.passThrough
    ):
        text_obj = tree_interceptor

    positions = (textInfos.POSITION_CARET, textInfos.POSITION_FIRST)
    last_error = None
    for position in positions:
        try:
            info = text_obj.makeTextInfo(position)
            info.expand(textInfos.UNIT_LINE)
            text = getattr(info, "text", "") or ""
            # Remove line terminators only. Preserve leading spaces because
            # they can be meaningful in terminals and editors.
            text = text.rstrip("\r\n")
            if text and not text.isspace():
                return text, text_obj, position
        except (LookupError, NotImplementedError, RuntimeError) as error:
            last_error = error

    # Some terminal providers expose the screen buffer but not POSITION_CARET
    # immediately after reactivation. In that case use the last non-empty
    # visual line from the story as a prompt/current-line fallback.
    try:
        info = text_obj.makeTextInfo(textInfos.POSITION_ALL)
        story = (getattr(info, "text", "") or "").replace("\r\n", "\n")
        for line in reversed(story.split("\n")):
            candidate = line.rstrip("\r")
            if candidate and not candidate.isspace():
                return candidate, text_obj, textInfos.POSITION_ALL
    except (LookupError, NotImplementedError, RuntimeError) as error:
        last_error = error

    if last_error:
        raise last_error
    return "", text_obj, None


def _speak_focused_caret_line(target_hwnd, target_pid=0, attempt=0):
    """Speak the real OS-focused object's current line after a MiniTray restore.

    The controller DLL only carries the MTREPORTLINE command into NVDA. The
    object and text are resolved here. Crucially, this uses objectWithFocus()
    rather than api.getFocusObject(), because the latter is a cached value and
    may still identify MiniTray's temporary focus bridge when Windows does not
    emit a fresh focus event for the restored UIA object.
    """
    try:
        foreground_hwnd = int(winUser.getForegroundWindow() or 0)
        if foreground_hwnd != target_hwnd:
            if attempt < REPORT_LINE_MAX_ATTEMPTS:
                core.callLater(
                    REPORT_LINE_RETRY_MS,
                    _speak_focused_caret_line,
                    target_hwnd,
                    target_pid,
                    attempt + 1,
                )
            else:
                log.warning(
                    "MiniTray line report foreground timeout: expected=%s actual=%s",
                    target_hwnd,
                    foreground_hwnd,
                )
            return

        obj, focus_source = _get_real_focus_object()
        if obj is None:
            if attempt < REPORT_LINE_MAX_ATTEMPTS:
                core.callLater(
                    REPORT_LINE_RETRY_MS,
                    _speak_focused_caret_line,
                    target_hwnd,
                    target_pid,
                    attempt + 1,
                )
            else:
                log.warning("MiniTray line report found no focused object")
            return

        root_hwnd = _root_window_handle(obj)
        # Do not reject solely because appModule.processID differs. Windows
        # Terminal, console hosts, and remote UIA providers can legitimately
        # expose the focused object from a different process than the top-level
        # application window.
        if root_hwnd and root_hwnd != target_hwnd:
            if attempt < REPORT_LINE_MAX_ATTEMPTS:
                core.callLater(
                    REPORT_LINE_RETRY_MS,
                    _speak_focused_caret_line,
                    target_hwnd,
                    target_pid,
                    attempt + 1,
                )
            else:
                log.warning(
                    "MiniTray line report focus timeout: expectedRoot=%s actualRoot=%s "
                    "source=%s object=%r",
                    target_hwnd,
                    root_hwnd,
                    focus_source,
                    obj,
                )
            return

        text, text_obj, position = _line_text_from_object(obj)
        if text:
            # Bypass our own quiet wrapper for this one requested line. The
            # quiet floor was reopened when MTREPORTLINE was parsed, but using
            # the original function also prevents this line from being mistaken
            # for another private controller command.
            _orig_speak([text])
            log.info(
                "MiniTray spoke restored line: source=%s root=%s pid=%s "
                "object=%s textInfoPosition=%s length=%s",
                focus_source,
                root_hwnd,
                _object_process_id(obj),
                type(text_obj).__name__,
                position,
                len(text),
            )
            return

        # A non-text focus (button, list item, etc.) should still be announced.
        obj.reportFocus()
        log.info(
            "MiniTray restored object had no line; reported focus: source=%s "
            "root=%s pid=%s object=%r",
            focus_source,
            root_hwnd,
            _object_process_id(obj),
            obj,
        )
    except Exception:
        log.exception(
            "Unable to speak MiniTray restored line: hwnd=%s pid=%s attempt=%s",
            target_hwnd,
            target_pid,
            attempt,
        )

def _finish_restore_title(mini_tray_hwnd, token):
    """Tell MiniTray the app/title utterance reached its end marker.

    Keep the quiet gate closed. MiniTray first activates the restored window
    and moves focus away from its saved child, then sends MTQUIET:0 immediately
    before applying the final ControlFocus. That ordinary Windows gainFocus
    event is what NVDA should announce.
    """
    try:
        ctypes.windll.user32.PostMessageW(
            mini_tray_hwnd,
            RESTORE_FOCUS_MESSAGE,
            token,
            0,
        )
    except Exception:
        log.exception("Unable to post MiniTray restore-focus callback")





TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _filetime_to_int(value):
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)


def _process_creation_time_100ns(pid):
    """Return process creation time as a Windows FILETIME integer."""
    kernel32 = ctypes.windll.kernel32
    handle = None
    close_handle = False
    try:
        if int(pid) == int(os.getpid()):
            handle = kernel32.GetCurrentProcess()
        else:
            kernel32.OpenProcess.argtypes = [
                wintypes.DWORD,
                wintypes.BOOL,
                wintypes.DWORD,
            ]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION,
                False,
                int(pid),
            )
            close_handle = True
        if not handle:
            return 0

        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            return 0
        return _filetime_to_int(creation)
    except Exception:
        return 0
    finally:
        if close_handle and handle:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass


def _snapshot_nvda_relaunch_processes():
    """Return {pid: exe} for NVDA launcher/replacement processes except self."""
    current_pid = int(os.getpid())
    result = {}
    snapshot = None

    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_PROCESSENTRY32W),
        ]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_PROCESSENTRY32W),
        ]
        kernel32.Process32NextW.restype = wintypes.BOOL

        snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snapshot in (None, 0, INVALID_HANDLE_VALUE):
            raise ctypes.WinError()

        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = bool(kernel32.Process32FirstW(snapshot, ctypes.byref(entry)))
        while ok:
            pid = int(entry.th32ProcessID or 0)
            exe = (entry.szExeFile or "").casefold()
            if pid and pid != current_pid:
                if exe == "nvda_slave.exe" or exe in {"nvda.exe", "nvda_uiaccess.exe"}:
                    result[pid] = exe
            ok = bool(kernel32.Process32NextW(snapshot, ctypes.byref(entry)))
    except Exception:
        return {}
    finally:
        if snapshot not in (None, 0, INVALID_HANDLE_VALUE):
            try:
                ctypes.windll.kernel32.CloseHandle(snapshot)
            except Exception:
                pass

    return result


def _initialize_nvda_relaunch_baseline():
    """Capture NVDA-related PIDs already present when this plugin instance starts."""
    global _NVDA_RELAUNCH_BASELINE_PIDS
    global _NVDA_RELAUNCH_BASELINE_READY
    global _NVDA_RELAUNCH_STARTUP_GRACE_UNTIL
    global _NVDA_RELAUNCH_PROCESS_CACHE_UNTIL
    global _NVDA_RELAUNCH_PROCESS_CACHE_VALUE

    processes = _snapshot_nvda_relaunch_processes()
    _NVDA_RELAUNCH_BASELINE_PIDS = set(processes)
    _NVDA_RELAUNCH_BASELINE_READY = True
    _NVDA_RELAUNCH_STARTUP_GRACE_UNTIL = (
        time.monotonic() + NVDA_RELAUNCH_STARTUP_GRACE_MS / 1000.0
    )
    _NVDA_RELAUNCH_PROCESS_CACHE_UNTIL = 0.0
    _NVDA_RELAUNCH_PROCESS_CACHE_VALUE = False

    log.info(
        "NVDA relaunch PID baseline initialized: currentPid=%s baseline=%r "
        "startupGraceMs=%s",
        os.getpid(),
        sorted((pid, processes[pid]) for pid in processes),
        NVDA_RELAUNCH_STARTUP_GRACE_MS,
    )


def _external_nvda_relaunch_process_present():
    """True only when a new NVDA-related PID appears after this plugin started.

    This avoids trying to infer old/new instance identity from process creation
    timestamps.  The old NVDA instance has a long-lived baseline; restart
    launcher/replacement PIDs are therefore new to it.  The freshly started
    replacement captures already-running old/launcher PIDs into its own
    baseline and, during a short startup grace period, absorbs any remaining
    launcher-chain PIDs instead of muting itself.
    """
    global _NVDA_RELAUNCH_BASELINE_PIDS
    global _NVDA_RELAUNCH_BASELINE_READY
    global _NVDA_RELAUNCH_PROCESS_CACHE_UNTIL
    global _NVDA_RELAUNCH_PROCESS_CACHE_VALUE

    now = time.monotonic()

    if not _NVDA_RELAUNCH_BASELINE_READY:
        _initialize_nvda_relaunch_baseline()
        return False

    # During replacement startup, any NVDA/slave process that appears is part
    # of the already-in-progress launch chain.  Absorb it permanently into this
    # process's baseline and never use it as evidence to mute the new instance.
    if now < _NVDA_RELAUNCH_STARTUP_GRACE_UNTIL:
        processes = _snapshot_nvda_relaunch_processes()
        new_pids = set(processes) - _NVDA_RELAUNCH_BASELINE_PIDS
        if new_pids:
            _NVDA_RELAUNCH_BASELINE_PIDS.update(new_pids)
            log.info(
                "NVDA relaunch startup baseline absorbed PIDs: %r",
                sorted((pid, processes[pid]) for pid in new_pids),
            )
        _NVDA_RELAUNCH_PROCESS_CACHE_UNTIL = (
            now + NVDA_RELAUNCH_PROCESS_CACHE_MS / 1000.0
        )
        _NVDA_RELAUNCH_PROCESS_CACHE_VALUE = False
        return False

    if now < _NVDA_RELAUNCH_PROCESS_CACHE_UNTIL:
        return bool(_NVDA_RELAUNCH_PROCESS_CACHE_VALUE)

    processes = _snapshot_nvda_relaunch_processes()
    new_pids = set(processes) - _NVDA_RELAUNCH_BASELINE_PIDS
    found = bool(new_pids)

    if found:
        log.info(
            "External NVDA relaunch new-PID evidence: currentPid=%s new=%r "
            "baseline=%r",
            os.getpid(),
            sorted((pid, processes[pid]) for pid in new_pids),
            sorted(_NVDA_RELAUNCH_BASELINE_PIDS),
        )

    _NVDA_RELAUNCH_PROCESS_CACHE_VALUE = found
    _NVDA_RELAUNCH_PROCESS_CACHE_UNTIL = (
        now + NVDA_RELAUNCH_PROCESS_CACHE_MS / 1000.0
    )
    return found


def _object_is_notification_area(obj):
    """Recognize tray HWNDs without walking accessibility providers."""
    if obj is None or _object_has_destroyed_window(obj):
        return False
    try:
        hwnd = int(getattr(obj, "windowHandle", 0) or 0)
    except Exception:
        return False
    seen = set()
    # Native parent links are cheap; obj.parent can synchronously block UIA/MSAA.
    for _ in range(16):
        if not hwnd or hwnd in seen:
            break
        seen.add(hwnd)
        cls = (_window_class_name(hwnd) or "").casefold()
        if (cls in {"shell_traywnd", "shell_secondarytraywnd", "traynotifywnd",
                    "notifyiconoverflowwindow"}
                or "traynotify" in cls or "notificationarea" in cls):
            return True
        try:
            parent = ctypes.windll.user32.GetAncestor
            parent.argtypes = [wintypes.HWND, wintypes.UINT]
            parent.restype = wintypes.HWND
            hwnd = int(parent(hwnd, 1) or 0)  # GA_PARENT, not a provider query.
        except Exception:
            break
    return False


def _arm_minitray_tray_focus_post_guard(
    target_hwnd=0,
    milliseconds=MINITRAY_TRAY_FOCUS_POST_GUARD_MS,
):
    """Quarantine delayed notification-area focus after MiniTray activity."""
    global _minitray_tray_focus_post_until
    global _minitray_tray_focus_post_target_hwnd

    try:
        target_hwnd = int(target_hwnd or 0)
    except Exception:
        target_hwnd = 0
    try:
        milliseconds = max(0, int(milliseconds or 0))
    except Exception:
        milliseconds = MINITRAY_TRAY_FOCUS_POST_GUARD_MS

    _minitray_tray_focus_post_target_hwnd = target_hwnd
    _minitray_tray_focus_post_until = max(
        _minitray_tray_focus_post_until,
        time.monotonic() + milliseconds / 1000.0,
    )


def _clear_minitray_tray_focus_post_guard(reason=""):
    """Release MiniTray tray-focus quarantine for genuine new user input."""
    global _minitray_tray_focus_post_until
    global _minitray_tray_focus_post_target_hwnd

    if _minitray_tray_focus_post_until:
        log.debug(
            "Released MiniTray tray-focus quarantine: reason=%s target=%s",
            reason,
            _minitray_tray_focus_post_target_hwnd,
        )
    _minitray_tray_focus_post_until = 0.0
    _minitray_tray_focus_post_target_hwnd = 0


def _minitray_should_suppress_notification_area_focus(obj, source="focus"):
    """Return True only for tray focus owned by a MiniTray transition."""
    if obj is None:
        return False

    now = time.monotonic()
    state = _deterministic_restore_state
    if not (
        (state is not None and state.get("phase") == "capturing")
        or (_quiet_until and now < _quiet_until)
        or now < _minitray_tray_focus_post_until
    ):
        return False
    if _object_has_destroyed_window(obj):
        return False
    is_tray = bool(_object_is_notification_area(obj))
    if not is_tray:
        # Windows 11 can expose notification buttons through the XAML
        # InputSite bridge, whose Win32 ancestor is not always one of the
        # classic TrayNotifyWnd/Shell_TrayWnd classes.  The leaking object
        # in the MiniTray trace identifies itself as SystemTrayIcon /
        # SystemTray.AccentButton, so recognize that native UIA identity.
        try:
            automation_id = (_uiaAutomationId(obj) or "").casefold()
        except Exception:
            automation_id = ""
        try:
            uia_element = getattr(obj, "UIAElement", None)
            uia_class = (
                getattr(uia_element, "currentClassName", "") or ""
            ).casefold()
        except Exception:
            uia_class = ""
        is_tray = (
            automation_id == "systemtrayicon"
            or uia_class == "systemtray.accentbutton"
        )
    if not is_tray:
        return False

    now = time.monotonic()
    state = _deterministic_restore_state
    if state is not None and state.get("phase") == "capturing":
        target_hwnd = int(state.get("hwnd", 0) or 0)
        _arm_minitray_tray_focus_post_guard(target_hwnd)
        log.info(
            "Suppressed notification-area focus during MiniTray restore: "
            "source=%s target=%s object=%s",
            source,
            target_hwnd,
            _focus_object_summary(obj),
        )
        return True

    if _quiet_until and now < _quiet_until:
        try:
            foreground_hwnd = int(winUser.getForegroundWindow() or 0)
        except Exception:
            foreground_hwnd = 0
        _arm_minitray_tray_focus_post_guard(foreground_hwnd)
        log.info(
            "Suppressed notification-area focus during MiniTray quiet window: "
            "source=%s foreground=%s object=%s",
            source,
            foreground_hwnd,
            _focus_object_summary(obj),
        )
        return True

    if now < _minitray_tray_focus_post_until:
        # Do not depend on the live foreground here.  The stale tray event
        # itself can temporarily move foreground/focus away from the restored
        # application.  _recordInputGesture clears this guard before genuine
        # keyboard navigation (including Win+B) is processed.
        log.info(
            "Suppressed delayed notification-area focus after MiniTray: "
            "source=%s target=%s object=%s",
            source,
            _minitray_tray_focus_post_target_hwnd,
            _focus_object_summary(obj),
        )
        return True

    return False


def _external_relaunch_tray_transition(obj=None):
    # Keep startup baseline absorption unchanged. Once startup is over, ordinary
    # editor speech cannot be a notification-area transition, so do not take a
    # system process snapshot for every spoken character.
    startup_grace = time.monotonic() < _NVDA_RELAUNCH_STARTUP_GRACE_UNTIL
    if startup_grace and not _external_nvda_relaunch_process_present():
        return False
    if obj is None:
        try:
            obj = api.getFocusObject()
        except Exception:
            obj = None
    if obj is None or not _object_is_notification_area(obj):
        return False
    return bool(startup_grace or _external_nvda_relaunch_process_present())


def _nvda_exit_restore_target_hwnd():
    """Return the last genuine application window worth reclaiming on shutdown."""
    candidates = []
    try:
        candidates.append(int(_last_real_foreground_hwnd or 0))
    except Exception:
        pass
    try:
        candidates.append(int((_startup_focus_record or {}).get("hwnd", 0) or 0))
    except Exception:
        pass

    seen = set()
    for hwnd in candidates:
        hwnd = int(hwnd or 0)
        if not hwnd or hwnd in seen:
            continue
        seen.add(hwnd)
        try:
            if _startup_focus_target_is_eligible(hwnd):
                return hwnd
        except Exception:
            continue
    return 0


def _nvda_exit_focus_hwnd_for_thread(thread_id):
    """Return the target GUI thread's remembered focused child HWND, if useful."""
    try:
        info = winUser.getGUIThreadInfo(int(thread_id or 0))
    except Exception:
        return 0
    for attr in ("hwndFocus", "hwndCaret", "hwndActive"):
        try:
            hwnd = int(getattr(info, attr, 0) or 0)
        except Exception:
            hwnd = 0
        if hwnd:
            return hwnd
    return 0


def _nvda_exit_restore_application_focus(reason="NVDA tray teardown"):
    """Reclaim the saved app before NVDA removes its notification-area icon.

    NVDA destroys global plugins before its tray icon.  Therefore the old
    instance still has one safe point where it can put OS foreground/keyboard
    focus back in the application while SpeechMode.off is already active.  When
    normal NVDA GUI teardown subsequently removes the tray icon, Explorer no
    longer owns keyboard focus and has no reason to advance to an adjacent tray
    button (network, battery, Teams, etc.).
    """
    global _nvda_exit_focus_restore_target_hwnd, _nvda_exit_focus_restore_count

    target = _nvda_exit_restore_target_hwnd()
    if not target:
        log.info(
            "NVDA exit pre-tray focus restore skipped: reason=%s no eligible target",
            reason,
        )
        return False

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    attached = []
    target_thread = 0
    foreground_thread = 0
    current_thread = 0
    desired_focus = 0

    try:
        current_thread = int(kernel32.GetCurrentThreadId() or 0)
        target_thread = int(user32.GetWindowThreadProcessId(target, None) or 0)
        try:
            foreground_before = int(user32.GetForegroundWindow() or 0)
        except Exception:
            foreground_before = 0
        foreground_thread = int(
            user32.GetWindowThreadProcessId(foreground_before, None) or 0
        ) if foreground_before else 0

        # Capture the application's own remembered child focus *before* changing
        # activation.  Inactive GUI threads generally retain hwndFocus, and that
        # gives us the terminal/editor/browser child rather than the top-level
        # frame whenever Windows exposes it.
        desired_focus = _nvda_exit_focus_hwnd_for_thread(target_thread)
        if desired_focus:
            try:
                root = int(user32.GetAncestor(desired_focus, 2) or desired_focus)  # GA_ROOT
            except Exception:
                root = desired_focus
            if root != target:
                desired_focus = 0

        # Attach the dying NVDA UI thread to both the current foreground input
        # queue and the target application's queue.  This avoids SetForegroundWindow
        # / SetFocus being rejected merely because Explorer's tray temporarily
        # owns the foreground during the restart handoff.
        for other_thread in (foreground_thread, target_thread):
            if not other_thread or not current_thread or other_thread == current_thread:
                continue
            pair = (current_thread, other_thread)
            if pair in attached:
                continue
            try:
                if user32.AttachThreadInput(current_thread, other_thread, True):
                    attached.append(pair)
            except Exception:
                pass

        try:
            user32.BringWindowToTop(target)
        except Exception:
            pass
        set_foreground_result = bool(user32.SetForegroundWindow(target))
        try:
            user32.SetActiveWindow(target)
        except Exception:
            pass

        if desired_focus:
            try:
                user32.SetFocus(desired_focus)
            except Exception:
                pass

        foreground_after = int(user32.GetForegroundWindow() or 0)
        focus_after = _nvda_exit_focus_hwnd_for_thread(target_thread)
        try:
            focus_root = int(user32.GetAncestor(focus_after, 2) or focus_after) if focus_after else 0
        except Exception:
            focus_root = focus_after

        # Do not perform provider/NVDA-object synchronization here.  This helper
        # can run from the WH_GETMESSAGE WM_QUIT hook, where a bounded Win32-only
        # foreground/focus handoff is much safer than re-entering accessibility
        # providers while wx is shutting down.  The replacement NVDA instance
        # will rebuild its own logical focus from this physical OS focus.
        _nvda_exit_focus_restore_target_hwnd = target
        _nvda_exit_focus_restore_count += 1
        success = foreground_after == target and (not focus_root or focus_root == target)
        log.info(
            "NVDA exit pre-tray focus restore: reason=%s target=%s title=%r "
            "foregroundBefore=%s setForeground=%s foregroundAfter=%s "
            "desiredFocus=%s focusAfter=%s focusRoot=%s count=%s success=%s",
            reason,
            target,
            _window_text(target),
            foreground_before,
            set_foreground_result,
            foreground_after,
            desired_focus,
            focus_after,
            focus_root,
            _nvda_exit_focus_restore_count,
            success,
        )
        return success
    except Exception:
        log.debugWarning(
            "Unable to restore application focus before NVDA tray teardown: reason=%s target=%s",
            reason,
            target,
            exc_info=True,
        )
        return False
    finally:
        for first, second in reversed(attached):
            try:
                user32.AttachThreadInput(first, second, False)
            except Exception:
                pass


def _guard_external_relaunch_tray_focus(obj=None, source="foreground"):
    """Mute before native notification-area speech is constructed."""
    if _nvda_exit_speech_guard_active():
        return True
    if not _external_relaunch_tray_transition(obj):
        return False

    _mute_nvda_exit_speech_immediate(
        "nvda_slave relaunch notification-area transition"
    )
    _nvda_exit_restore_application_focus(
        "external relaunch notification-area transition"
    )
    try:
        debug_obj = _focus_object_summary(obj) if obj is not None else "<unknown>"
    except Exception:
        debug_obj = repr(obj)
    log.info(
        "Suppressed notification-area focus during external NVDA relaunch: "
        "source=%s object=%s",
        source,
        debug_obj,
    )
    return True


WH_GETMESSAGE = 3


def _mute_nvda_exit_speech_immediate(reason):
    """Minimal no-UI mute safe to call from the UI thread message hook."""
    global _nvda_exit_speech_guard_until
    _nvda_exit_speech_guard_until = (
        time.monotonic() + NVDA_EXIT_SPEECH_GUARD_MAX_MS / 1000.0
    )

    # Stop any active read-all first.
    try:
        if speechSayAll.SayAllHandler.isRunning():
            speechSayAll.SayAllHandler.stop()
    except Exception:
        pass

    # cancelSpeech becomes a no-op once SpeechMode.off is active, so cancel
    # first and then make every later speech request in this dying process inert.
    try:
        if _orig_cancel_speech is not None:
            _orig_cancel_speech()
        else:
            speech.cancelSpeech()
    except Exception:
        pass
    try:
        speech.setSpeechMode(speech.SpeechMode.off)
    except Exception:
        log.exception("Unable to set NVDA speech mode off during %s", reason)
        return False

    log.info("NVDA exit speech muted immediately: reason=%s", reason)
    return True


def _nvda_getmessage_hook(nCode, wParam, lParam):
    """Observe WM_QUIT before wx.MainLoop consumes it.

    The NVDA desktop shortcut launches a second process. nvda.pyw posts
    WM_QUIT directly to the old instance, so neither ExitDialog nor the normal
    restart command gets a chance to mute first.
    """
    try:
        if int(nCode) >= 0 and lParam:
            msg = ctypes.cast(
                lParam,
                ctypes.POINTER(wintypes.MSG),
            ).contents
            if int(msg.message) == int(winUser.WM_QUIT):
                if not _nvda_exit_speech_guard_active():
                    _mute_nvda_exit_speech_immediate(
                        "external WM_QUIT before wx.MainLoop exit"
                    )
                    _nvda_exit_restore_application_focus(
                        "external WM_QUIT before wx.MainLoop exit"
                    )
    except Exception:
        # A message hook must never break NVDA's dispatch path.
        try:
            log.debugWarning("WM_QUIT message hook failed", exc_info=True)
        except Exception:
            pass

    try:
        return ctypes.windll.user32.CallNextHookEx(
            _nvda_wm_quit_hook_handle or 0,
            nCode,
            wParam,
            lParam,
        )
    except Exception:
        return 0


def _install_nvda_wm_quit_hook():
    """Install a WH_GETMESSAGE hook on NVDA's main/UI thread."""
    global _nvda_wm_quit_hook_handle, _nvda_wm_quit_hook_proc

    if _nvda_wm_quit_hook_handle:
        return True

    try:
        hook_factory = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
        hook_type = hook_factory(
            ctypes.c_ssize_t,
            ctypes.c_int,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )
        _nvda_wm_quit_hook_proc = hook_type(_nvda_getmessage_hook)

        user32 = ctypes.windll.user32
        user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int,
            hook_type,
            wintypes.HINSTANCE,
            wintypes.DWORD,
        ]
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.CallNextHookEx.argtypes = [
            wintypes.HHOOK,
            ctypes.c_int,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL

        thread_id = int(getattr(core, "mainThreadId", 0) or 0)
        if not thread_id:
            thread_id = int(ctypes.windll.kernel32.GetCurrentThreadId() or 0)

        handle = user32.SetWindowsHookExW(
            WH_GETMESSAGE,
            _nvda_wm_quit_hook_proc,
            None,
            thread_id,
        )
        if not handle:
            raise ctypes.WinError()
        _nvda_wm_quit_hook_handle = handle
        log.info(
            "Installed NVDA WM_QUIT pre-dispatch hook: threadId=%s",
            thread_id,
        )
        return True
    except Exception:
        _nvda_wm_quit_hook_handle = None
        _nvda_wm_quit_hook_proc = None
        log.exception("Unable to install NVDA WM_QUIT pre-dispatch hook")
        return False


def _remove_nvda_wm_quit_hook():
    global _nvda_wm_quit_hook_handle, _nvda_wm_quit_hook_proc
    handle = _nvda_wm_quit_hook_handle
    _nvda_wm_quit_hook_handle = None
    if handle:
        try:
            ctypes.windll.user32.UnhookWindowsHookEx(handle)
        except Exception:
            log.debugWarning("Unable to remove NVDA WM_QUIT hook", exc_info=True)
    _nvda_wm_quit_hook_proc = None


def _active_nvda_exit_dialog():
    """Return the visible foreground NVDA ExitDialog, or None.

    This deliberately uses the actual wx/Python dialog class rather than its
    localized window title, so it works in every NVDA UI language.
    """
    try:
        foreground_hwnd = int(winUser.getForegroundWindow() or 0)
    except Exception:
        foreground_hwnd = 0
    if not foreground_hwnd:
        return None

    try:
        windows = tuple(wx.GetTopLevelWindows())
    except Exception:
        return None

    for window in windows:
        try:
            if not isinstance(window, gui.ExitDialog):
                continue
            if not window.IsShown():
                continue
            try:
                hwnd = int(window.GetHandle() or 0)
            except Exception:
                hwnd = int(getattr(window, "Handle", 0) or 0)
            if hwnd and hwnd == foreground_hwnd:
                return window
        except Exception:
            continue
    return None


def _wx_focus_is_cancel_button(dialog):
    """Whether the current wx focus is the ExitDialog's Cancel control."""
    try:
        focus = wx.Window.FindFocus()
    except Exception:
        focus = None
    if focus is None:
        return False

    # Ensure the focused wx control belongs to this ExitDialog.
    try:
        top = wx.GetTopLevelParent(focus)
        if top is not dialog:
            return False
    except Exception:
        return False

    try:
        if int(focus.GetId()) == int(wx.ID_CANCEL):
            return True
    except Exception:
        pass
    return False


def _wx_focus_is_committing_button(dialog):
    """Whether Space is on a non-Cancel button in the ExitDialog."""
    try:
        focus = wx.Window.FindFocus()
    except Exception:
        focus = None
    if focus is None:
        return False
    try:
        if wx.GetTopLevelParent(focus) is not dialog:
            return False
    except Exception:
        return False
    try:
        if not isinstance(focus, wx.Button):
            return False
    except Exception:
        return False
    try:
        return int(focus.GetId()) != int(wx.ID_CANCEL)
    except Exception:
        return True


def _mute_for_nvda_exit_dialog_commit(gesture):
    """Mute speech before a keyboard commit closes NVDA's ExitDialog.

    inputCore.decide_executeGesture runs before the gesture is dispatched, so
    SpeechMode.off is already active before wx destroys the dialog and Windows
    can move focus through the notification area.

    Enter/NumpadEnter activates the dialog's default action from most controls,
    except when Cancel itself has focus. Space commits only when a non-Cancel
    wx.Button has focus. Escape and Cancel are intentionally untouched.
    """
    dialog = _active_nvda_exit_dialog()
    if dialog is None:
        return False

    keys = _normalized_gesture_keys(gesture)
    commit = False

    if keys in {
        frozenset({"enter"}),
        frozenset({"numpadenter"}),
    }:
        commit = not _wx_focus_is_cancel_button(dialog)
    elif keys == frozenset({"space"}):
        commit = _wx_focus_is_committing_button(dialog)

    if not commit:
        return False

    _arm_nvda_exit_speech_guard("NVDA ExitDialog pre-dispatch commit")
    log.info(
        "NVDA ExitDialog commit muted before gesture dispatch: keys=%r",
        sorted(keys),
    )
    return True


def _nvda_exit_speech_guard_active():
    return bool(
        _nvda_exit_speech_guard_until
        and time.monotonic() < float(_nvda_exit_speech_guard_until or 0.0)
    )


def _arm_nvda_exit_speech_guard(reason="NVDA shutdown"):
    """Commit the dying NVDA process to silence before GUI/tray teardown."""
    global _nvda_exit_speech_guard_until
    _nvda_exit_speech_guard_until = (
        time.monotonic() + NVDA_EXIT_SPEECH_GUARD_MAX_MS / 1000.0
    )

    # Preserve the last genuine application. NVDA's own Exit dialog and
    # TextInputHost are rejected by _startup_focus_target_is_eligible.
    try:
        _remember_last_real_foreground(
            int(winUser.getForegroundWindow() or 0),
            "NVDA exit trigger",
        )
        _persist_focus_cache()
    except Exception:
        log.debugWarning("Unable to persist pre-exit focus cache", exc_info=True)

    _mute_nvda_exit_speech_immediate(reason)
    _nvda_exit_restore_application_focus(reason)


def _nvda_trigger_exit_wrapper(*args, **kwargs):
    """Fallback mute for exit paths that bypass NVDA's ExitDialog."""
    result = _orig_nvda_trigger_exit(*args, **kwargs)
    if result and not _nvda_exit_speech_guard_active():
        _arm_nvda_exit_speech_guard("core.triggerNVDAExit committed")
    return result


_nvda_trigger_exit_wrapper._conceptSphereQuietExitMute = True


def _install_nvda_exit_guard_hook():
    global _orig_nvda_trigger_exit
    current = getattr(core, "triggerNVDAExit", None)
    if current is None:
        log.warning("core.triggerNVDAExit unavailable; exit speech mute not installed")
        return False
    if getattr(current, "_conceptSphereQuietExitMute", False):
        current = getattr(current, "_conceptSphereOrigTriggerExit", None) or current
    if _orig_nvda_trigger_exit is None:
        _orig_nvda_trigger_exit = current
    _nvda_trigger_exit_wrapper._conceptSphereOrigTriggerExit = _orig_nvda_trigger_exit
    core.triggerNVDAExit = _nvda_trigger_exit_wrapper
    return True


def _remove_nvda_exit_guard_hook():
    if _orig_nvda_trigger_exit is None:
        return
    if getattr(core, "triggerNVDAExit", None) is _nvda_trigger_exit_wrapper:
        core.triggerNVDAExit = _orig_nvda_trigger_exit


def _capture_startup_chromium_focus_fragment(sequence):
    global _startup_chromium_focus_fragments
    target = int(_startup_chromium_target_hwnd or 0)
    if not target or _window_class_name(target).casefold() != "chrome_widgetwin_1":
        return

    # The startup speech guard intentionally receives *all* NVDA speech while the
    # saved Chromium window is being reclaimed.  That can include transient
    # Explorer notification-area focus such as a network/battery tray button.
    # Suppress that speech, but never feed it into Chromium's focus normalizer:
    # doing so can make a shell button look like the browser's browse-caret leaf
    # and replay it in the final deterministic startup snapshot.
    try:
        focus_obj = api.getFocusObject()
    except Exception:
        focus_obj = None
    try:
        focus_root = int(_root_window_handle(focus_obj) or 0) if focus_obj is not None else 0
    except Exception:
        focus_root = 0
    if focus_root != target:
        log.info(
            "Discarded non-target speech from Chromium startup focus capture: "
            "generation=%s target=%s focusRoot=%s focus=%s speech=%r",
            _startup_speech_guard_generation,
            target,
            focus_root,
            _focus_object_summary(focus_obj) if focus_obj is not None else "None",
            _plain_strings(sequence or []),
        )
        return

    values = [
        " ".join(value.split()).strip()
        for value in _plain_strings(sequence or [])
        if isinstance(value, str) and value.strip()
    ]
    if not values:
        return
    title_norm = _alt_tab_text_norm(_window_text(target))
    if values and title_norm and _alt_tab_text_norm(values[0]) == title_norm:
        values = values[1:]
        if values and values[0].casefold() == "window":
            values = values[1:]
    if not values:
        return
    fragments = list(_startup_chromium_focus_fragments or [])
    fragments.append(values)
    _startup_chromium_focus_fragments = fragments[-20:]
    log.info(
        "Buffered Chromium startup native focus fragment for normalization: "
        "generation=%s target=%s focusRoot=%s speech=%r",
        _startup_speech_guard_generation, target, focus_root, values,
    )


def _speak(speechSequence, *args, **kwargs):
    global _quiet_until, _menu_announcement_serial, _hide_announcement_serial
    global _restore_final_announcement_serial, _minitray_compact_menu_until
    global _minitray_menu_waiting_for_navigation
    global _minitray_menu_initial_speech_pending
    global _minitray_menu_direct_item_spoken

    sequence = speechSequence
    mirror_result = getattr(globalVars, "_conceptSphereMirrorFolderCompletionSpeech", "")
    if mirror_result and _plain_strings(sequence) == [mirror_result]:
        # Only the notification add-on's synchronous, identified result speech.
        return _orig_speak(sequence, *args, **kwargs)
    if _mirrorfolder_sync_raw_caption(sequence):
        return None
    if _foreground_application_owns_focus_speech(sequence=sequence):
        first = _first_string(sequence)
        # Private MiniTray controls retain their general-plugin owner.
        if not (isinstance(first, str) and first.startswith("\x01MT")):
            _yield_application_focus_speech()
            return _orig_speak(sequence, *args, **kwargs)


    # Final safety net for nvda_slave.exe launchNVDA -r. If notification-area
    # speech was constructed before event-level interception, discard it here
    # before the real speech.speak/synth path.
    if not _nvda_exit_speech_guard_active():
        try:
            focus_obj = api.getFocusObject()
        except Exception:
            focus_obj = None
        if _external_relaunch_tray_transition(focus_obj):
            _mute_nvda_exit_speech_immediate(
                "nvda_slave relaunch tray speech boundary"
            )
            log.info(
                "Suppressed notification-area speech during external NVDA "
                "relaunch: speech=%r",
                _plain_strings(sequence),
            )
            return

    # IMPORTANT DIAGNOSTIC: this is intentionally the first operation in the
    # hook, before MiniTray, deterministic restore, Alt+Tab, quiet-window,
    # desktop, appModule extensions, or any other conceptSphereQuiet classifier.
    _raw_speech_diagnostic(sequence, args, kwargs)

    first_text = _first_string(sequence)

    # SpeechMode.off is authoritative during a committed NVDA shutdown.
    # While this plugin is still alive, also discard teardown speech here.
    # The exit WAV is separate from speech.speak and remains unaffected.
    if _nvda_exit_speech_guard_active():
        log.info(
            "Suppressed speech during NVDA exit teardown: speech=%r",
            _plain_strings(sequence),
        )
        return

    dialog_handling_active = _native_nvda_dialog_handling_active()

    # NVDA restart is a protected focus handoff. Suppress notification-area
    # chatter and any browser virtual-buffer/Say-All speech until one explicit
    # startup focus snapshot is delivered through _orig_speak.
    if not dialog_handling_active and _startup_speech_guard_active():
        global _allow_native_plugins_reloaded_until
        try:
            reload_text = " ".join(_plain_strings(sequence)).strip().casefold()
        except Exception:
            reload_text = ""
        if (
            reload_text == "plugins reloaded"
            and float(time.monotonic())
            <= float(_allow_native_plugins_reloaded_until or 0.0)
        ):
            _allow_native_plugins_reloaded_until = 0.0
            log.info("Allowed native Plugins reloaded confirmation through startup guard")
            return _orig_speak(sequence, *args, **kwargs)
        _capture_startup_chromium_focus_fragment(sequence)
        log.info(
            "Suppressed native speech during NVDA startup focus guard: speech=%r",
            _plain_strings(sequence),
        )
        return

    # NVDA Find owns virtual-caret movement independently of the application's
    # real focus. During the bounded return window preserve NVDA's own result
    # speech instead of forcing it through real-focus identity checks.
    if not dialog_handling_active and _handle_nvda_find_speech(sequence):
        return

    # MiniTray restore is an internal control command, not ordinary speech.
    # It must be recognized before nested-modal speech suppression because the
    # restore command is emitted while the MiniTray menu/dialog handoff guard is
    # still active.  Once accepted, deterministic MiniTray restore becomes the
    # sole owner of the returned foreground; cancel the generic post-modal watch
    # so it cannot start a competing ordinary window-focus transaction later.
    native_restore = _parse_native_restore(first_text)
    if native_restore is not None:
        target_hwnd, target_pid, spoken_prefix = native_restore
        modal_state = _modal_followup_state
        if modal_state is not None:
            modal_generation = int(modal_state.get("generation", 0) or 0)
            log.info(
                "MiniTray native restore preempted nested modal handoff: "
                "modalGeneration=%s targetHwnd=%s targetPid=%s",
                modal_generation,
                target_hwnd,
                target_pid,
            )
            _finish_modal_followup_watch(
                modal_generation,
                "MiniTray native restore command owns returned foreground",
                announce_current=False,
            )
        _arm_native_restore_handoff(target_hwnd, target_pid, spoken_prefix)
        return

    # MiniTray transport packets are control messages, never user-facing speech.
    # Consume the quiet/menu commands before the native-dialog passthrough.
    # The MiniTray UI itself is a real dialog, so handling these commands later
    # lets them leak straight to the synthesizer as literal MTQUIET / MTMENU text.
    safe_quiet_ms = _parse_safe_quiet(first_text)
    if safe_quiet_ms is not None:
        if safe_quiet_ms:
            _quiet_until = max(
                _quiet_until,
                time.monotonic() + safe_quiet_ms / 1000.0,
            )
        elif not _minitray_queue_busy():
            _quiet_until = 0.0

        if not _minitray_queue_busy():
            try:
                speech.cancelSpeech()
            except Exception:
                log.debugWarning(
                    "Unable to perform safe MiniTray speech cancellation",
                    exc_info=True,
                )
        else:
            log.info(
                "MiniTray safe cancel preserved active/queued announcement: "
                "active=%s pending=%s",
                _minitray_announcement_active,
                len(_minitray_announcement_queue),
            )
        log.info(
            "Consumed MiniTray safe-quiet transport before native dialog passthrough: ms=%s",
            safe_quiet_ms,
        )
        return

    menu_announcement = _parse_menu(first_text)
    if menu_announcement is not None:
        tail_ms, spoken_text = menu_announcement

        # Current MiniTray sends the selected first-row text in MTMENU. Speak
        # that row directly and suppress the dialog/list/native selection-state
        # packets until the utterance completes. This intentionally removes the
        # former "MiniTray menu" preamble.
        compact_ms = max(1000, int(tail_ms or 0) + 350)
        _minitray_compact_menu_until = max(
            _minitray_compact_menu_until,
            time.monotonic() + compact_ms / 1000.0,
        )
        _minitray_menu_waiting_for_navigation = True
        _minitray_menu_initial_speech_pending = None
        _minitray_menu_direct_item_spoken = False
        _extend_quiet_for_minitray(tail_ms)
        try:
            if _orig_cancel_speech is not None:
                _orig_cancel_speech()
            else:
                speech.cancelSpeech()
        except Exception:
            log.debugWarning(
                "Unable to cancel competing speech for MiniTray direct first item",
                exc_info=True,
            )

        first_item = (spoken_text or "").strip()
        # Compatibility: never reintroduce the obsolete generic container label.
        if first_item.casefold() == "minitray menu":
            first_item = ""

        if first_item:
            _minitray_menu_direct_item_spoken = True
            _orig_speak([
                first_item,
                CallbackCommand(
                    _minitray_menu_initial_item_finished,
                    name="MiniTray direct first item finished",
                ),
            ])
            log.info(
                "Consumed MiniTray menu transport; spoke selected first row directly: "
                "tailMs=%s guardMs=%s text=%r",
                tail_ms,
                compact_ms,
                first_item,
            )
        else:
            # Older/empty payload: allow the first native item packet to arrive,
            # but keep the structural suppression guard active. The first useful
            # item will be normalized in the native-dialog branch below.
            log.info(
                "Consumed MiniTray menu transport with no direct first-row text; "
                "waiting for native first item: tailMs=%s guardMs=%s",
                tail_ms,
                compact_ms,
            )
        return

    # MTNAV remains private transport. If the user moves before the opening
    # label finishes, abandon the staged original item and let the new selection
    # be announced natively rather than speaking a stale first item afterward.
    if first_text == POPUP_NAVIGATION_COMMAND:
        _minitray_menu_waiting_for_navigation = False
        _minitray_menu_initial_speech_pending = None
        _minitray_menu_direct_item_spoken = False
        _minitray_compact_menu_until = 0.0
        _cancel_minitray_speech_for_user_input("MiniTray popup navigation")
        log.info("Consumed MiniTray navigation transport before native dialog passthrough")
        return

    ms = _parse_sentinel(first_text)
    if ms is not None:
        if ms:
            _quiet_until = max(
                _quiet_until,
                time.monotonic() + ms / 1000.0,
            )
        elif not _minitray_queue_busy():
            _quiet_until = 0.0
            _menu_announcement_serial += 1
            _hide_announcement_serial += 1
            _restore_final_announcement_serial += 1
        log.info(
            "Consumed MiniTray quiet transport before native dialog passthrough: ms=%s",
            ms,
        )
        return

    # MiniTray's focus bridge is a private implementation-detail dialog. It
    # must be consumed before the generic "real dialog => native NVDA" bypass;
    # otherwise the bridge briefly becoming foreground can leak its caption and
    # edit/blank ancestry before the real restore handoff is armed.
    if _should_suppress_minitray_bridge_speech(sequence):
        return

    if (
        not dialog_handling_active
        and not (isinstance(first_text, str) and first_text.startswith("\x01"))
        and _native_menu_handling_active()
    ):
        _yield_native_menu_focus_speech("native menu speech passthrough")
        if _background_focus_speech_guard_should_suppress(sequence):
            return
        log.info("Passing native menu speech unchanged: speech=%r", _plain_strings(sequence))
        return _orig_speak(sequence, *args, **kwargs)

    if dialog_handling_active:
        # MiniTray's popup is intentionally a real dialog, but its dialog/list
        # ancestry is redundant once MTMENU has told us this is the compact
        # tray-menu handoff. Suppress only those two structural packets; all
        # focused item speech still goes through untouched.
        if _should_suppress_compact_minitray_menu_scaffolding(sequence, args, kwargs):
            return

        # Do not classify, buffer, deduplicate, replace, or suppress any other
        # real dialog's native NVDA speech. In particular, this prevents an
        # appModule's stale editor/tree candidate from replacing the dialog text
        # and its genuinely focused button.
        return _orig_speak(sequence, *args, **kwargs)

    policy_handled, policy_result = _policy_dialog_speech(sequence, args, kwargs)
    if policy_handled:
        return policy_result


    if _background_focus_speech_guard_should_suppress(sequence):
        return

    # Provider-specific appModules may observe native focus speech before the
    # generic transaction handlers. They do not speak here; they only submit a
    # normalized candidate back through the application-neutral bridge above.
    _notify_focused_appmodule_focus_speech(sequence, source="native speech")

    # When a modal button destroys one dialog and another is expected from the
    # same process, keep the transient owner/previous-window focus quiet.
    if _modal_followup_watch_active():
        log.info(
            "Suppressed transient speech during nested modal handoff: speech=%r",
            _plain_strings(sequence),
        )
        return

    det_state = _deterministic_restore_state
    if det_state is not None and det_state.get("phase") == "capturing":
        # MiniTray restore now shares Alt+Tab's speech ownership model: the
        # restored title is spoken once, then NVDA's own focus presentation is
        # passed through directly with only a repeated leading title removed.
        if _handle_minitray_native_restore_speech(sequence, args, kwargs):
            return

    alt_handled, alt_result = _handle_alt_tab_speech(sequence, args, kwargs)
    if alt_handled:
        return alt_result

    window_handled, window_result = _handle_window_focus_speech(sequence, args, kwargs)
    if window_handled:
        return window_result

    if _is_executable_path_window_speech(sequence):
        log.info(
            "Suppressed executable-path window title: speech=%r",
            _plain_strings(sequence),
        )
        return

    if _notify_focused_appmodule_speech(sequence):
        return

    if _native_restore_passthrough_active():
        return _orig_speak(sequence, *args, **kwargs)

    # Keep MiniTray close-result text, but deliberately do not steer focus to
    # the popup or notification area. Those focus behaviors are part of the
    # generic focus reset requested for this baseline build.
    close_menu = _parse_close_menu(first_text)
    if close_menu is not None:
        _popup_hwnd, spoken_text = close_menu
        _minitray_menu_waiting_for_navigation = False
        _minitray_menu_initial_speech_pending = None
        _minitray_compact_menu_until = 0.0
        _queue_minitray_announcement("final", spoken_text, tail_ms=350)
        return

    close_tray = _parse_close_tray(first_text)
    if close_tray is not None:
        mini_tray_hwnd, remove_icon, spoken_text = close_tray
        _minitray_menu_waiting_for_navigation = False
        _minitray_menu_initial_speech_pending = None
        _minitray_compact_menu_until = 0.0
        _queue_minitray_announcement("final", spoken_text, tail_ms=350)
        if remove_icon:
            try:
                ctypes.windll.user32.PostMessageW(
                    int(mini_tray_hwnd),
                    TRAY_ICON_HIDE_MESSAGE,
                    0,
                    0,
                )
            except Exception:
                log.exception("Unable to post MiniTray tray-icon hide callback")
        return

    hide_focus = _parse_hide_focus(first_text)
    if hide_focus is not None:
        tail_ms, target_hwnd, target_pid, spoken_text = hide_focus
        _queue_minitray_announcement(
            "hide_focus",
            spoken_text,
            tail_ms=tail_ms,
            delay_ms=HIDE_FOCUS_PREPARE_DELAY_MS,
            target_hwnd=target_hwnd,
            target_pid=target_pid,
        )
        return

    hide_announcement = _parse_hide_final(first_text)
    if hide_announcement is not None:
        tail_ms, spoken_text = hide_announcement
        _queue_minitray_announcement(
            "hide",
            spoken_text,
            tail_ms=tail_ms,
            delay_ms=HIDE_FINAL_ANNOUNCE_DELAY_MS,
        )
        return

    restore_final = _parse_restore_final(first_text)
    if restore_final is not None:
        _tail_ms, target_hwnd, target_pid, spoken_text = restore_final
        title = _window_text(target_hwnd).strip()
        prefix = (spoken_text or "").strip()
        if title:
            prefix_norm = _alt_tab_text_norm(prefix.rstrip(". "))
            title_norm = _alt_tab_text_norm(title)
            if prefix_norm == title_norm:
                prefix = ""
            elif prefix_norm.endswith(title_norm):
                cut = len(prefix) - len(title)
                prefix = prefix[:cut].rstrip(" .,:;-—")
        _arm_native_restore_handoff(target_hwnd, target_pid, prefix)
        log.info(
            "Routed legacy MiniTray restore-final command through native Alt+Tab-parity handoff: "
            "hwnd=%s pid=%s prefix=%r",
            target_hwnd, target_pid, prefix,
        )
        return

    # These private commands are retained because they are part of MiniTray's
    # hide/restore focus compatibility path.
    save_focus = _parse_focus_cache_command(first_text, SAVE_FOCUS_PREFIX)
    if save_focus is not None:
        target_hwnd, target_pid = save_focus
        _remember_current_focus(target_hwnd, target_pid)
        return

    restore_saved_focus = _parse_focus_cache_command(
        first_text,
        RESTORE_SAVED_FOCUS_PREFIX,
    )
    if restore_saved_focus is not None:
        target_hwnd, target_pid = restore_saved_focus
        restore_state = _restore_transaction_for_hwnd(target_hwnd)
        if (
            restore_state is not None
            or _deterministic_restore_state_for_hwnd(target_hwnd) is not None
        ):
            return
        core.callLater(
            SAVED_FOCUS_RETRY_MS,
            _restore_cached_focus,
            target_hwnd,
            target_pid,
            0,
        )
        return

    report_line = _parse_report_line(first_text)
    if report_line is not None:
        target_hwnd, target_pid = report_line
        restore_state = _restore_transaction_for_hwnd(target_hwnd)
        if (
            restore_state is not None
            or _deterministic_restore_state_for_hwnd(target_hwnd) is not None
        ):
            return
        _quiet_until = 0.0
        core.callLater(
            REPORT_LINE_RETRY_MS,
            _speak_focused_caret_line,
            target_hwnd,
            target_pid,
            0,
        )
        return

    final_focus = _parse_final_focus(first_text)
    if final_focus is not None:
        mini_tray_hwnd, token, spoken_text = final_focus
        replacement = list(sequence)
        for index, item in enumerate(replacement):
            if isinstance(item, str):
                replacement[index] = spoken_text
                break
        replacement.append(
            CallbackCommand(
                lambda hwnd=mini_tray_hwnd, value=token: _finish_restore_title(hwnd, value),
                name="MiniTray native focus handoff",
            )
        )
        return _orig_speak(replacement, *args, **kwargs)

    final_text = _parse_final(first_text)
    if final_text is not None:
        try:
            _arm_minitray_tray_focus_post_guard(
                int(winUser.getForegroundWindow() or 0)
            )
        except Exception:
            _arm_minitray_tray_focus_post_guard(0)
        _queue_minitray_announcement(
            "final",
            final_text,
            tail_ms=350,
        )
        return

    mode_guard = _parse_mode_guard(first_text)
    if mode_guard is not None:
        mode_token, timeout_ms = mode_guard
        if timeout_ms:
            _arm_minitray_mode_guard(mode_token, timeout_ms)
        else:
            _release_minitray_mode_guard(mode_token, "MiniTray explicit release")
        return

    restore_handled, restore_result = _handle_restore_transaction_speech(
        sequence,
        args,
        kwargs,
    )
    if restore_handled:
        return restore_result

    if _quiet_until:
        if time.monotonic() < _quiet_until:
            # Preserve native terminal prompt speech only for the subsequent
            # explicit MTHIDEFOCUS transaction.
            _capture_minitray_quiet_terminal_focus(sequence)
            return
        _quiet_until = 0.0

    # One narrow desktop speech guard remains: OneDrive/Explorer can recreate
    # the focused desktop icon and emit the same name repeatedly while idle.
    if _shouldSuppressDesktopSpeech(sequence):
        return

    # Apart from the isolated Alt+Tab transaction above, no ordinary
    # foreground, close-reveal, desktop-focus, terminal-focus, or generic focus
    # speech processing is performed here.
    return _orig_speak(sequence, *args, **kwargs)


_speak._conceptSphereQuiet = True               # marker, see _install_speak_hook


def _arm_minitray_menu_mask_guard(restore_state):
    """Keep a bounded mask-only tail even if native focus finishes first."""
    global _minitray_menu_mask_context
    _minitray_menu_mask_context = {
        "generation": restore_state["generation"],
        "hwnd": restore_state["hwnd"],
        "expires_at": restore_state["expires_at"],
    }


def _ignore_minitray_menu_mask_key(hook_state, vkCode, scanCode, extended, injected, pressed):
    """Identify the configured injected mask before NVDA creates a gesture.

    The injection flag is supplied by winInputHook from LLKHF_INJECTED, never
    inferred from an empty key name, held Shift, or the current key state.
    An accepted down owns its matching up even if the handoff ends between
    them. An unpaired up goes through normal handling to release any state
    NVDA recorded before this guard was armed.
    """
    global _minitray_menu_mask_context
    context = _minitray_menu_mask_context
    if context is not None and time.monotonic() >= context["expires_at"]:
        _minitray_menu_mask_context = context = None

    key = (vkCode, scanCode, bool(extended))
    pending = hook_state.get("pending")
    paired = pending is not None and pending["key"] == key
    ignore = False
    if vkCode == MINITRAY_MENU_MASK_VK and injected:
        if pressed and (context is not None or paired):
            context = context if context is not None else pending["context"]
            hook_state["pending"] = {"key": key, "context": context}
            ignore = True
        elif not pressed and paired:
            context = pending["context"]
            hook_state["pending"] = None
            ignore = True

    # Only the short MiniTray handoff and the accepted mask's matching release
    # are traced. This also identifies a different raw key if the hypothesis
    # behind the earlier "shift+" log turns out to be wrong on the user's PC.
    if context is not None:
        try:
            log.info(
                "MiniTray restore raw key: event=%s vk=0x%02X scan=0x%03X "
                "extended=%s injected=%s action=%s generation=%s hwnd=%s",
                "down" if pressed else "up", vkCode, scanCode,
                bool(extended), bool(injected),
                "ignore menu mask in NVDA; pass to Windows" if ignore else "normal NVDA handling",
                context["generation"], context["hwnd"],
            )
        except Exception:
            # Logging must not change an already-decided key-pair policy.
            pass
    return ignore


def _release_focus_handoffs_for_physical_alt():
    """Stop old restoration work before the native Alt/menu event is handled."""
    global _physical_alt_interrupt_until
    _physical_alt_interrupt_until = time.monotonic() + 0.5
    reason = "physical Alt press"
    # Invalidate pending appModule probes/guards even if cached focus still
    # refers to Task Switching instead of the restored application's child.
    module = (_alt_tab_state or {}).get("focus_app_module")
    hook = getattr(module, "conceptSphereObserveInputGesture", None)
    if not callable(hook):
        hook = _focused_appmodule_hook("conceptSphereObserveInputGesture")
    if callable(hook):
        try:
            hook(None)
        except Exception:
            pass
    _abort_alt_tab_for_user_input(reason)
    _abort_window_focus_for_user_input(reason)
    if _deterministic_restore_state is not None:
        _finish_deterministic_restore(
            int(_deterministic_restore_state.get("generation", 0)), reason,
        )
    if _startup_focus_restore_pending:
        _cancel_startup_focus_restore(reason)
    elif _startup_speech_guard_active():
        _finish_startup_speech_guard(int(_startup_speech_guard_generation or 0), reason)
    _cancel_minitray_speech_for_user_input(reason)
    if _orig_cancel_speech is not None:
        _orig_cancel_speech()
    log.info("Physical Alt canceled restoration speech; native menu handling resumes")


def _observe_physical_alt_key(hook_state, vkCode, extended, injected, pressed):
    """Distinguish a fresh Alt press from Alt+Tab release and AltGr/injection."""
    global _physical_alt_interrupt_until
    if injected:
        return
    is_left_alt = vkCode == 0xA4 or (vkCode == 0x12 and not extended)
    if not is_left_alt:
        if pressed:
            _physical_alt_interrupt_until = 0.0
        return
    if not pressed:
        hook_state["physical_alt_down"] = False
        state = _alt_tab_state
        if state is not None and not state.get("alt_released"):
            # A down/up/down sequence can fit between polling ticks. Record
            # the edge immediately; the queued release is generation-checked.
            state["physical_alt_release_seen"] = True
            core.callLater(0, _alt_tab_on_alt_release, int(state.get("generation", 0)))
        return
    if hook_state.get("physical_alt_down"):
        return
    hook_state["physical_alt_down"] = True
    state = _alt_tab_state
    if state is not None and not (state.get("alt_released") or state.get("physical_alt_release_seen")):
        return
    _release_focus_handoffs_for_physical_alt()


def _observe_physical_input(hook_state, vkCode, extended, injected, pressed):
    """Record physical input edges, never injected gesture.send() events.

    This runs in the existing hook: no new Windows hook, polling, provider calls,
    or key text logging. Modifier autorepeat is not a new stop-speech command;
    repeating a non-modifier *is* a new navigation command.
    """
    if injected:
        return
    key = (int(vkCode), bool(extended))
    down = hook_state.setdefault("physical_input_down", set())
    if not pressed:
        down.discard(key)
        return
    is_modifier = int(vkCode) in {
        0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5,
    }
    repeated = key in down
    down.add(key)
    if repeated and is_modifier:
        return
    epoch = hook_state.setdefault("physical_input_epoch", object())
    serial = int(hook_state.get("physical_input_serial", 0)) + 1
    hook_state["physical_input_serial"] = serial
    # One immutable assignment lets the main thread read a consistent stamp.
    hook_state["physical_input_stamp"] = (epoch, serial)


def getPhysicalInputStamp():
    """Return an opaque input identity, or None when observation is unavailable."""
    state = _minitray_menu_mask_hook_state
    if state is None or not state.get("enabled"):
        return None
    return state.get("physical_input_stamp")


def _make_minitray_menu_mask_callback(previous, pressed, hook_state):
    def callback(vkCode, scanCode, extended, injected):
        if hook_state["enabled"]:
            try:
                _observe_physical_input(hook_state, vkCode, extended, injected, pressed)
            except Exception:
                log.debugWarning("Physical input observation failed", exc_info=True)
            try:
                if _ignore_minitray_menu_mask_key(
                    hook_state, vkCode, scanCode, extended, injected, pressed,
                ):
                    # True means CallNextHookEx, NOT swallow the Windows key.
                    # Returning before keyboardHandler prevents both our input
                    # observer and NVDA's speech-cancellation/typed-key paths.
                    return True
            except Exception:
                log.debugWarning("MiniTray menu-mask filter failed; passing key through NVDA", exc_info=True)
            try:
                _observe_physical_alt_key(hook_state, vkCode, extended, injected, pressed)
            except Exception:
                log.debugWarning("Physical Alt focus handoff failed; passing key through NVDA", exc_info=True)
        return previous(vkCode, scanCode, extended, injected)

    callback._conceptSphereMenuMaskOriginal = previous
    callback._conceptSphereMenuMaskState = hook_state
    return callback


def _make_physical_mouse_callback(previous, hook_state):
    def callback(message, x, y, injected):
        try:
            if hook_state["enabled"] and not injected and message in {
                0x0201, 0x0204, 0x0207, 0x020B, 0x020A, 0x020E,
            }:
                # Button-down or wheel input supersedes an earlier focus handoff.
                # Pointer coordinates and motion are neither stored nor logged.
                serial = int(hook_state.get("physical_input_serial", 0)) + 1
                hook_state["physical_input_serial"] = serial
                epoch = hook_state.setdefault("physical_input_epoch", object())
                hook_state["physical_input_stamp"] = (epoch, serial)
        except Exception:
            log.debugWarning("Physical mouse observation failed", exc_info=True)
        return previous(message, x, y, injected)

    callback._conceptSphereMenuMaskOriginal = previous
    callback._conceptSphereMenuMaskState = hook_state
    return callback


def _install_minitray_menu_mask_hook():
    """Wrap the existing NVDA callbacks without registering another OS hook.

    NVDA 2026.1.1's decide_handleRawKey does not expose `injected`; returning
    False from that decider would also block the mask from Windows. These
    callbacks expose the flag and let us bypass only NVDA's interpretation.
    """
    global _minitray_menu_mask_hook_state
    if _minitray_menu_mask_hook_state is not None:
        return
    try:
        import winInputHook
        originals = []
        for name in ("keyDownCallback", "keyUpCallback", "mouseCallback"):
            previous = getattr(winInputHook, name, None)
            # Recover from a reload where terminate did not run, without ever
            # wrapping our own active wrapper or building a recursive chain.
            while hasattr(previous, "_conceptSphereMenuMaskOriginal"):
                previous._conceptSphereMenuMaskState["enabled"] = False
                previous = previous._conceptSphereMenuMaskOriginal
            if not callable(previous):
                if name == "mouseCallback":
                    continue  # Optional during partial/secure startup.
                raise RuntimeError("NVDA keyboard callback unavailable: " + name)
            originals.append((name, previous))
        state = {"enabled": True, "pending": None, "hooks": [], "module": winInputHook}
        for name, previous in originals:
            callback = (
                _make_physical_mouse_callback(previous, state)
                if name == "mouseCallback"
                else _make_minitray_menu_mask_callback(previous, name == "keyDownCallback", state)
            )
            state["hooks"].append((name, previous, callback))
        for name, previous, callback in state["hooks"]:
            setattr(winInputHook, name, callback)
        _minitray_menu_mask_hook_state = state
        log.info("Installed MiniTray injected vkE8 menu-mask filter before NVDA keyboard handling")
    except Exception:
        log.exception("Unable to install MiniTray menu-mask filter")


def _remove_minitray_menu_mask_hook():
    global _minitray_menu_mask_hook_state, _minitray_menu_mask_context
    state = _minitray_menu_mask_hook_state
    _minitray_menu_mask_hook_state = None
    _minitray_menu_mask_context = None
    if state is None:
        return
    # Another add-on may have wrapped us since installation. Disable our
    # retained callbacks and restore only slots still owned by this instance.
    state["enabled"] = False
    state["pending"] = None
    for name, previous, callback in state["hooks"]:
        if getattr(state["module"], name, None) is callback:
            setattr(state["module"], name, previous)


def _install_cancel_speech_hook():
    global _orig_cancel_speech

    current = speech.cancelSpeech
    if getattr(current, "_conceptSphereQuietCancel", False):
        current = getattr(current, "_conceptSphereOrigCancel", None) or current
    if _orig_cancel_speech is None:
        _orig_cancel_speech = current

    _cancel_speech._conceptSphereOrigCancel = _orig_cancel_speech
    speech.cancelSpeech = _cancel_speech
    try:
        speech.speech.cancelSpeech = _cancel_speech
    except AttributeError:
        pass


def _remove_cancel_speech_hook():
    if _orig_cancel_speech is None:
        return

    if speech.cancelSpeech is _cancel_speech:
        speech.cancelSpeech = _orig_cancel_speech
    try:
        if speech.speech.cancelSpeech is _cancel_speech:
            speech.speech.cancelSpeech = _orig_cancel_speech
    except AttributeError:
        pass


def _install_speak_hook():
    """Wrap speech.speak, without ever wrapping our own wrapper.

    A plugin reload gives this module a fresh namespace, so _orig_speak starts
    out None again. If terminate() did not run first, the naive version would
    capture the previous _speak and recurse.
    """
    global _orig_speak
    current = speech.speak
    if getattr(current, "_conceptSphereQuiet", False):
        current = getattr(current, "_conceptSphereOrig", None) or current
    if _orig_speak is None:
        _orig_speak = current
    _speak._conceptSphereOrig = _orig_speak
    # Patch both names: modules that did "from speech import speak" hold a
    # reference to the package attribute, others reach speech.speech.speak.
    speech.speak = _speak
    try:
        speech.speech.speak = _speak
    except AttributeError:
        pass


def _remove_speak_hook():
    if _orig_speak is None:
        return
    if speech.speak is _speak:
        speech.speak = _orig_speak
    try:
        if speech.speech.speak is _speak:
            speech.speech.speak = _orig_speak
    except AttributeError:
        pass


# ---------------------------------------------------- focus helper metadata

def _appName(obj):
    return (getattr(getattr(obj, "appModule", None), "appName", "") or "").lower()


















def _gesture_is_modifier_only(gesture):
    keys = _normalized_gesture_keys(gesture)
    if not keys:
        return False
    modifiers = {
        "alt", "shift", "control", "ctrl", "windows", "win",
        "leftalt", "rightalt", "leftshift", "rightshift",
        "leftcontrol", "rightcontrol", "leftctrl", "rightctrl",
        "leftwindows", "rightwindows", "leftwin", "rightwin",
    }
    return all(key in modifiers for key in keys)


def _gesture_is_control_key_only(gesture):
    """Return True for a bare left/right/generic Ctrl modifier gesture."""
    keys = _normalized_gesture_keys(gesture)
    control_keys = {
        "control", "ctrl", "leftcontrol", "rightcontrol",
        "leftctrl", "rightctrl",
    }
    return bool(keys) and all(key in control_keys for key in keys)


def _gesture_is_windows_key_only(gesture):
    """Treat Win by itself as a real shell-opening action during startup.

    Win is technically a modifier, but unlike a bare Shift/Ctrl/Alt press it
    opens Start/Search and immediately transfers focus.  Startup speech guards
    therefore must release before Windows handles it.
    """
    keys = _normalized_gesture_keys(gesture)
    windows_keys = {
        "windows", "win", "leftwindows", "rightwindows", "leftwin", "rightwin",
    }
    return bool(keys) and all(key in windows_keys for key in keys)


class SessionExitSound:
    """Play NVDA's exit wave once during a committed Windows session ending.

    Windows can terminate the process as soon as EVT_END_SESSION returns, so
    playback must finish synchronously. NVDA's own handler still saves config
    and clears braille; its duplicate exit wave is the only sound we suppress.
    Add-on reload and ordinary application exits never initiate playback.
    """

    def __init__(self):
        self._app = None
        self._wave = None
        self._ending = False
        self._playing = False
        self._played = False
        self._path = os.path.normcase(os.path.abspath(os.path.join(globalVars.appDir, 'waves', 'exit.wav')))
        self._end_handler = self._on_end_session
        self._wave_handler = self._allow_wave

    def start(self):
        if self._app is not None:
            return True
        try:
            import nvwave
            app = wx.GetApp()
            if app is None:
                return False
            self._wave = nvwave
            self._wave.decide_playWaveFile.register(self._wave_handler)
            self._app = app
            if app.Bind(wx.EVT_END_SESSION, self._end_handler) is False:
                raise RuntimeError('Unable to bind Windows session-end event')
            return True
        except Exception:
            self.stop()
            log.debugWarning('Unable to install Windows session-end sound', exc_info=True)
            return False

    def _allow_wave(self, fileName, **kwargs):
        try:
            if os.path.normcase(os.path.abspath(fileName)) != self._path or self._playing:
                return True
            if self._ending and self._played:
                return False
            # Also recognize the native handler when it runs before ours.
            self._played = True
        except (TypeError, ValueError, OSError):
            pass
        return True

    def _on_end_session(self, event):
        try:
            self._ending = True
            if not self._played and self._wave is not None:
                self._playing = True
                self._wave.playWaveFile(self._path, asynchronous=False)
                self._played = True
        except Exception:
            log.debugWarning('Unable to play Windows session-end sound', exc_info=True)
        finally:
            self._playing = False
            # Keep NVDA's native config-save and braille-cleanup handler.
            event.Skip()

    def stop(self):
        app, self._app = self._app, None
        if app is not None:
            try:
                app.Unbind(wx.EVT_END_SESSION, handler=self._end_handler)
            except Exception:
                log.debugWarning('Unable to unbind Windows session-end sound', exc_info=True)
        wave, self._wave = self._wave, None
        if wave is not None:
            try:
                wave.decide_playWaveFile.unregister(self._wave_handler)
            except Exception:
                log.debugWarning('Unable to unregister exit-wave deduplication', exc_info=True)


# ------------------------------------------------------------ the plugin

class GlobalPlugin(globalPluginHandler.GlobalPlugin):

    def __init__(self, *args, **kwargs):
        global _last_observed_foreground_hwnd, _last_real_foreground_hwnd
        global _allow_native_plugins_reloaded_until
        super().__init__(*args, **kwargs)
        try:
            announce_plugins_reloaded = bool(
                getattr(globalVars, "_windowsUiEnhancementsReloadRequested", False)
            )
            if announce_plugins_reloaded:
                delattr(globalVars, "_windowsUiEnhancementsReloadRequested")
        except Exception:
            announce_plugins_reloaded = False
        if announce_plugins_reloaded:
            _allow_native_plugins_reloaded_until = float(time.monotonic()) + 1.5
        try:
            _last_observed_foreground_hwnd = int(winUser.getForegroundWindow() or 0)
        except Exception:
            _last_observed_foreground_hwnd = 0
        if _startup_focus_target_is_eligible(_last_observed_foreground_hwnd):
            _last_real_foreground_hwnd = _last_observed_foreground_hwnd
        self._inputGestureObserver = self._recordInputGesture
        inputCore.decide_executeGesture.register(self._inputGestureObserver)
        _install_minitray_menu_mask_hook()
        _install_background_event_ownership_hook()
        _install_speak_hook()
        _install_cancel_speech_hook()
        log.info("ConceptSphere Tools %s: native dialog focus and speech", NATIVE_DIALOG_FIX_VERSION)
        _initialize_nvda_relaunch_baseline()
        _install_nvda_exit_guard_hook()
        _install_nvda_wm_quit_hook()
        self._sessionExitSound = SessionExitSound()
        self._sessionExitSound.start()
        _load_persistent_focus_cache()
        try:
            if not _native_nvda_dialog_handling_active():
                _schedule_startup_focus_restore()
        except Exception:
            log.debugWarning("Unable to schedule NVDA startup focus restoration", exc_info=True)
        # Seed the generic per-window last-focused-descendant cache. It is
        # used by MiniTray and, when a reactivated window falls back to a broad
        # structural container, by the bounded descendant-focus restoration path.
        try:
            _remember_usable_focus_object(api.getFocusObject(), source="startup")
        except Exception:
            log.debugWarning("Unable to seed MiniTray focus memory", exc_info=True)
        log.info(
            "windows_ui_enhancements loaded - build=2026.10.21-application-speech-boundary-v4; "
            "live foreground menu mode bypasses ordinary title/focus capture and cancellation protection, including the initial Context/menu packet before an item has focus; delayed title/focus callbacks release when a native menu takes ownership; "
            "native menus with a directly foreground-owned menu owner retain native handling even when the tray owner is hidden or keyboard focus is changing; strict helper checks apply only to otherwise unowned hidden helpers; stale background speech guards release when ownership becomes valid; "
            "injected vkE8 menu-mask down/up events bypass NVDA during a bounded MiniTray restore handoff, remain visible to Windows, and carry raw-key diagnostics; physical Ctrl retains normal speech interruption; "
            "deterministic foreground transitions block fresh-buffer auto Say All, NVDA ExitDialog/WM_QUIT plus per-instance PID-baseline nvda_slave relaunch detection mute only the long-running dying instance before notification-area speech, delayed Alt+Tab foregrounds remain captured up to 4.5 seconds, startup rejects Windows shell helpers and minimized windows and otherwise falls back directly to Desktop, "
            "Alt+F4 now validates newly exposed same-browser Chromium foregrounds and recovers from focusless orphan Chrome_WidgetWin_1 windows using only pre-close visible targets or Desktop; released Alt+Tab now binds the selected target by its real foreground HWND/PID even when Task Switching retains an old dynamic caption, immediately cancels and replaces that stale caption with the live bound-window title, and lets a later real gainFocus invalidate an earlier appModule candidate during a short settle window so terminal focus replaces stale tree focus; real dialogs (#32770 or NVDA Role.DIALOG) now bypass ordinary window-focus transactions, nested-modal speech ownership, appModule focus substitution, and dialog cancellation/suppression so native NVDA exclusively presents their caption, content, focused control, state changes, and close/return behavior; MiniTray control transport (including MTQUIET, MTMENU, and MTNAV) is consumed before native dialog passthrough so private packets never reach the synthesizer; MiniTray popup open now speaks the already-selected first row directly with no generic MiniTray-menu preamble and no selected/not-selected suffix, while redundant dialog/list/native duplicate packets stay suppressed and MTNAV remains silent transport for later navigation; MiniTray's private focus-bridge window is consumed at foreground/focus-event and speech boundaries before generic native-dialog passthrough, so its caption and edit/blank ancestry cannot leak during restore; provider-specific focus ranking is delegated to opt-in appModules only during explicit startup/Alt+Tab/MiniTray/window-focus restoration transactions; ordinary application and browser navigation remains native NVDA, while this global plugin retains foreground ownership, bounded settling, and title/focus transaction timing; every event from an unowned background top-level window is rejected before NVDA dispatch, and a final speech-boundary guard rejects speech while NVDA's cached focus belongs to a background root; active native #32768 popup menus are accepted only when Win32 GUITHREADINFO ties their live menu owner to the foreground window, while live Toolbar2000/TBX custom menus require matching foreground process/thread and active/input state, including revalidated capture-only hidden modal helpers and VCL application-proxy/foreground-ancestor owners when keyboard focus remains on the foreground form/menu, and Start/Search-owned WebView2 context-menu surfaces, owned dialogs, and explicit focus handoffs retain native speech; MiniTray restores use the same title-deduped native NVDA focus passthrough as Alt+Tab, protect the Ctrl that triggered the restore until key-up, and hold transient console edit/blank focus until the real terminal prompt settles; Win-alone now releases startup speech guards before Start/Search opens; near-immediate duplicate native focus re-presentations are suppressed across applications only when the focus identity is unchanged (with a narrow Chromium ordering fallback); Alt+Tab buffers useful target focus that arrives before Alt release, accepts an initial title only when corroborated by the task switcher or the real target window, and rejects generic role-only strings as selected titles; Chromium startup and Alt+Tab now share one normalized native focus model: document/landmark/form/region/section/grouping/pane containers use structural context plus the nearest short native browse descendant, oversized virtual-buffer page dumps are rejected, complete role-bearing leaves outrank trailing name-only echoes, and exact repeated PowerShell prompts are suppressed only during protected focus handoffs, all without accessibility-tree traversal, and fast-release Alt+Tab now binds the selected title from the real foreground HWND before Explorer focus content such as Items View can be misclassified as a title; in Chromium browse mode, a complete role-bearing native browse-caret leaf now outranks unrelated DOM/system focus on restore, while focus mode still keeps system focus authoritative; Explorer Alt+Tab now freezes the cancellable Items View context and combines it with the redirected selected list item as one deterministic focus presentation; physical Ctrl now always bypasses deterministic cancellation guards and immediately stops in-progress title/focus speech while preserving the active focus transaction; Escape in NVDA Log Viewer still cancels in-progress speech at key-down and posts WM_CLOSE immediately before the GUI retry path; Escape/Alt+F4 still verify the viewer is gone/hidden and restore/synchronize the underlying application, which is then explicitly re-announced through the normal deterministic title + focused-control window-focus transaction even when Windows emits no fresh focus event; generic Find/modal/startup guards remain retained"
        )


    def terminate(self):
        global _quiet_until, _menu_announcement_serial, _hide_announcement_serial
        global _restore_final_announcement_serial
        global _alt_tab_state
        global _window_focus_state
        global _minitray_announcement_active
        global _minitray_announcement_scheduled
        global _minitray_announcement_generation
        global _minitray_current_announcement
        global _minitray_bridge_chatter_until
        global _minitray_compact_menu_until
        global _minitray_menu_waiting_for_navigation
        global _minitray_menu_initial_speech_pending
        global _background_focus_guard_until
        global _background_focus_rejected_root
        global _background_focus_expected_foreground
        global _modal_followup_state
        global _nvda_find_state
        global _alt_f4_orphan_state
        # Fallback for a core build where the pre-GUI cleanup wrapper could not
        # be installed: a committed NVDA shutdown sets this private core flag
        # before globalPluginHandler terminates us.
        try:
            if bool(getattr(core, "_hasShutdownBeenTriggered", False)) and not _nvda_exit_speech_guard_active():
                _arm_nvda_exit_speech_guard("NVDA plugin termination fallback")
        except Exception:
            pass
        exiting_nvda = _nvda_exit_speech_guard_active()
        _quiet_until = 0.0
        _modal_followup_state = None
        _nvda_find_state = None
        if _alt_f4_orphan_state is not None:
            _finish_alt_f4_orphan_guard(
                int(_alt_f4_orphan_state.get("generation", 0) or 0),
                "plugin terminated",
            )
        try:
            _finish_startup_speech_guard(
                int(_startup_speech_guard_generation or 0),
                "plugin terminated",
            )
        except Exception:
            pass
        _menu_announcement_serial += 1
        _hide_announcement_serial += 1
        _restore_final_announcement_serial += 1
        _minitray_announcement_generation += 1
        _minitray_announcement_queue.clear()
        _minitray_announcement_active = False
        _minitray_announcement_scheduled = False
        _minitray_current_announcement = None
        _minitray_bridge_chatter_until = 0.0
        _minitray_compact_menu_until = 0.0
        _minitray_menu_waiting_for_navigation = False
        _minitray_menu_initial_speech_pending = None
        _background_focus_guard_until = 0.0
        _background_focus_rejected_root = 0
        _background_focus_expected_foreground = 0
        if _alt_tab_state is not None:
            _finish_alt_tab_transaction(
                int(_alt_tab_state.get("generation", 0)),
                "plugin terminated",
            )
        if _window_focus_state is not None:
            _window_focus_finish(
                int(_window_focus_state.get("generation", 0)),
                "plugin terminated",
            )
        if _nvda_log_viewer_close_state is not None:
            _finish_nvda_log_viewer_close_restore(
                int(_nvda_log_viewer_close_state.get("generation", 0) or 0),
                "plugin terminated",
            )
        _clear_native_restore_handoff()
        _clear_native_restore_passthrough()
        _cancel_all_restore_transactions("plugin terminated")
        _release_all_browser_restore_guards("plugin terminated")
        if _deterministic_restore_state:
            _finish_deterministic_restore(
                int(_deterministic_restore_state.get("generation", 0)),
                "plugin terminated",
            )
        # Preserve the last genuine application foreground even if Windows has
        # already moved the live foreground to the notification area during
        # NVDA shutdown/reload.
        try:
            current_hwnd = int(winUser.getForegroundWindow() or 0)
            _remember_last_real_foreground(current_hwnd, "plugin terminate")
        except Exception:
            pass
        _persist_focus_cache()
        _saved_focus_objects.clear()
        _recovered_terminal_objects.clear()
        _recovered_generic_focus_objects.clear()
        _last_usable_focus_by_window.clear()
        self._sessionExitSound.stop()
        try:
            inputCore.decide_executeGesture.unregister(self._inputGestureObserver)
        except Exception:
            log.debugWarning(
                "Unable to unregister windows_ui_enhancements input observer",
                exc_info=True,
            )
        # Global plugins terminate before NVDA destroys its notification-area
        # icon.  Reassert the genuine application foreground/focus at this last
        # safe point; normal NVDA GUI teardown will remove the tray icon *after*
        # this returns, while Explorer no longer owns keyboard focus.
        if exiting_nvda:
            _nvda_exit_restore_application_focus("global plugin terminate before tray removal")

        # Always restore our monkey patches. On a real exit/restart,
        # SpeechMode.off was set synchronously when core.triggerNVDAExit
        # committed, so the dying process remains silent after this plugin is
        # gone. On an add-on reload, speech mode is untouched.
        _remove_nvda_wm_quit_hook()
        _remove_nvda_exit_guard_hook()
        _remove_background_event_ownership_hook()
        _remove_minitray_menu_mask_hook()
        _remove_cancel_speech_hook()
        _remove_speak_hook()
        if exiting_nvda:
            log.info("NVDA exit remains muted by SpeechMode.off after plugin termination")
        super().terminate()


    @staticmethod
    def _plainTabEditableFocus():
        """Return the focused writable text field, if there is one."""
        try:
            focus = api.getFocusObject()
            if focus is None:
                return None
            states = focus.states
            if states.intersection((controlTypes.State.READONLY, controlTypes.State.UNAVAILABLE)):
                return None
            role = focus.role
            if role == controlTypes.Role.EDITABLETEXT or (
                controlTypes.State.EDITABLE in states
                and role in (controlTypes.Role.DOCUMENT, controlTypes.Role.PANE, controlTypes.Role.SECTION)
            ):
                return focus
        except Exception:
            # Some Windows accessibility providers lose their object during a focus change.
            return None
        return None

    @staticmethod
    def _preparePlainTabEcho(gesture):
        """Report unmodified Tab while editing a text field."""
        if getattr(gesture, "mainKeyName", "").casefold() != "tab":
            return
        if _normalized_gesture_keys(gesture) != frozenset({"tab"}):
            return
        if _native_nvda_dialog_handling_active():
            return
        if config.conf["keyboard"]["speakCommandKeys"]:
            return

        original_report = gesture.reportExtra
        if getattr(original_report, "_windowsUiPlainTabEcho", False):
            return

        def announce_if_still_editing(editor, label):
            if eventHandler.isPendingEvents("gainFocus"):
                return
            if GlobalPlugin._plainTabEditableFocus() is editor:
                speech.speakMessage(label)

        def report_extra():
            original_report()
            editor = GlobalPlugin._plainTabEditableFocus()
            if editor is not None:
                # Let the app handle Tab and NVDA process any resulting focus change.
                core.callLater(65, announce_if_still_editing, editor, gesture.displayName)

        report_extra._windowsUiPlainTabEcho = True
        gesture.reportExtra = report_extra

    def _recordInputGesture(self, gesture):
        """Observe Alt+Tab, MiniTray ownership, and narrow desktop state."""
        if _normalized_gesture_keys(gesture) == {"control", "alt", "shift", "m"}:
            globalVars._conceptSphereMirrorFolderSyncAt = time.monotonic()
            globalVars._conceptSphereMirrorFolderFocusSeenAt = None
            _mirrorfolder_sync_quiet_target(int(winUser.getForegroundWindow() or 0))
        self._preparePlainTabEcho(gesture)
        if _foreground_application_owns_focus_speech():
            _yield_application_focus_speech()
            return True
        global _desktop_input_serial, _minitray_menu_mask_context
        # A verified injected mask never reaches this observer. Any gesture
        # which does reach it takes ownership and ends the mask-only tail.
        _minitray_menu_mask_context = None
        _clear_minitray_tray_focus_post_guard("user input")
        _desktop_input_serial += 1

        gesture_reason = (
            "+".join(sorted(_normalized_gesture_keys(gesture))) or "user input"
        )

        # Stamp the gesture before NVDA queues its initial cancel and script.
        # A delayed script must not adopt a newer key's cancellation ownership.
        try:
            if not hasattr(gesture, "_conceptSpherePhysicalInputStamp"):
                gesture._conceptSpherePhysicalInputStamp = getPhysicalInputStamp()
        except Exception:
            pass

        # The global-plugin module is replaced during NVDA+Ctrl+F3, so retain
        # this one-shot request on globalVars, whose identity survives plugin
        # teardown and recreation. The new instance announces through NVDA's
        # native ui.message path after all plugins finish loading.
        try:
            reload_keys = _normalized_gesture_keys(gesture)
            if (
                "f3" in reload_keys
                and "control" in reload_keys
                and bool(
                    reload_keys.intersection(
                        {"nvda", "insert", "numpadinsert", "capslock"}
                    )
                )
            ):
                setattr(
                    globalVars,
                    "_windowsUiEnhancementsReloadRequested",
                    True,
                )
        except Exception:
            pass

        # Some NVDA/keyboard-hook builds surface a bare Ctrl modifier through
        # decide_executeGesture, while others cancel speech before a gesture is
        # dispatched.  Handle both: this pre-dispatch path is a fallback for the
        # former, while _cancel_speech's physical-key check covers the latter.
        # Do not consume Ctrl and do not terminate the focus transaction.
        if _gesture_is_control_key_only(gesture):
            try:
                det_state = _deterministic_restore_state
                if _minitray_trigger_ctrl_guard_active(det_state):
                    det_state["suppressed_trigger_ctrl_cancel"] = int(
                        det_state.get("suppressed_trigger_ctrl_cancel", 0) or 0
                    ) + 1
                    log.info(
                        "Ignored bare Ctrl pre-dispatch from the MiniTray restore "
                        "gesture until release: generation=%s hwnd=%s count=%s",
                        det_state.get("generation", 0),
                        det_state.get("hwnd", 0),
                        det_state.get("suppressed_trigger_ctrl_cancel", 0),
                    )
                elif _notify_focused_appmodule_physical_ctrl_cancel_speech():
                    log.info(
                        "Ignored bare Ctrl pre-dispatch from focused appModule "
                        "trigger gesture until release"
                    )
                else:
                    _focus_policy_call("cancel_pending_focus", _alt_tab_state)
                    if _policy_queue_focus_immediately(_window_focus_state):
                        _window_focus_state["policy_focus_cancelled"] = True
                    if _orig_cancel_speech is not None:
                        _orig_cancel_speech()
                    log.info(
                        "Bare Ctrl pre-dispatch immediately canceled speech: "
                        "altTabGeneration=%s altTabPhase=%s windowGeneration=%s windowPhase=%s",
                        int((_alt_tab_state or {}).get("generation", 0) or 0),
                        (_alt_tab_state or {}).get("phase", ""),
                        int((_window_focus_state or {}).get("generation", 0) or 0),
                        (_window_focus_state or {}).get("phase", ""),
                    )
            except Exception:
                log.debugWarning(
                    "Unable to honor bare Ctrl immediate speech cancellation",
                    exc_info=True,
                )

        # NVDA's confirmation dialog can begin losing foreground focus before
        # core.triggerNVDAExit() is called. Mute here, pre-dispatch, so the
        # notification-area focus churn never reaches the synth.
        _mute_for_nvda_exit_dialog_commit(gesture)

        startup_user_action = (
            not _gesture_is_modifier_only(gesture)
            or _gesture_is_windows_key_only(gesture)
        )
        if _startup_focus_restore_pending and startup_user_action:
            _cancel_startup_focus_restore("user input: " + gesture_reason)
        elif _startup_speech_guard_active() and startup_user_action:
            _finish_startup_speech_guard(
                int(_startup_speech_guard_generation or 0),
                "user input: " + gesture_reason,
            )

        # The Log Viewer can retain NVDA logical focus even after Windows has
        # already exposed the application underneath. Consume Escape/Alt+F4 here
        # so the keystroke can never leak to that underlying application. The GUI
        # thread closes the actual wx frame, verifies it is gone/hidden, then
        # explicitly restores and synchronizes the application focus.
        if _arm_nvda_log_viewer_close_restore(gesture):
            if _window_focus_state is not None:
                _window_focus_finish(
                    int(_window_focus_state.get("generation", 0) or 0),
                    "NVDA Log Viewer close consumed",
                )
            if _alt_f4_orphan_state is not None:
                _finish_alt_f4_orphan_guard(
                    int(_alt_f4_orphan_state.get("generation", 0) or 0),
                    "NVDA Log Viewer close consumed",
                )
            _cancel_minitray_speech_for_user_input(gesture_reason)
            return False

        # Arm NVDA Find before its own dialog is created. This is a virtual-caret
        # transaction and deliberately has priority over the generic modal
        # follow-up watcher.
        _arm_nvda_find_handoff(gesture)
        find_dialog_action = _nvda_find_handle_dialog_input(gesture)

        # An explicit dialog action should interrupt the currently speaking
        # dialog immediately. Do this *before* the nested-modal guard is armed,
        # because that guard suppresses ordinary NVDA cancelSpeech calls while
        # it protects the handoff to a possible child dialog.
        if not NATIVE_NVDA_DIALOG_HANDLING:
            _cancel_dialog_speech_for_action(gesture)

        # Arm before Windows processes Enter/Space/Escape/Alt+F4 so the old modal HWND/PID is
        # still available even if the control destroys its dialog immediately.
        # NVDA Find is excluded: its return target is a virtual-caret result, not
        # a new application modal.
        if (
            not NATIVE_NVDA_DIALOG_HANDLING
            and find_dialog_action is None
            and not _nvda_exit_speech_guard_active()
        ):
            _arm_modal_followup_watch(gesture)

        # Once a delivered/capturing Find result receives new real user input,
        # release its late-speech guard before NVDA processes that input.
        find_state = _nvda_find_state
        if (
            find_state is not None
            and find_state.get("phase") in {"capturing", "delivered"}
            and not _gesture_is_modifier_only(gesture)
        ):
            _finish_nvda_find_handoff(
                int(find_state.get("generation", 0) or 0),
                "user input: " + gesture_reason,
            )

        # Alt+F4 still follows the ordinary/native input path.  The Chromium
        # guard is observational until a newly exposed same-browser foreground
        # remains structurally focusless beyond its bounded settle window.
        is_alt_f4 = _is_alt_f4_gesture(gesture)
        if is_alt_f4:
            _arm_alt_f4_diagnostic()
            _arm_alt_f4_orphan_guard()
        elif _alt_f4_orphan_state is not None and not _gesture_is_modifier_only(gesture):
            _finish_alt_f4_orphan_guard(
                int(_alt_f4_orphan_state.get("generation", 0) or 0),
                "user input: " + gesture_reason,
            )

        if _is_alt_tab_gesture(gesture):
            if _window_focus_state is not None:
                _abort_window_focus_for_user_input("Alt+Tab")
            # Alt+Tab is explicit user ownership, so release any previous
            # MiniTray post-speech protection before arming the isolated
            # task-switcher transaction.
            if _deterministic_restore_state is not None:
                _finish_deterministic_restore(
                    int(_deterministic_restore_state.get("generation", 0)),
                    "user input: " + gesture_reason,
                )
            _cancel_minitray_speech_for_user_input(gesture_reason)
            _start_alt_tab_transaction(gesture)
            return True

        alt_tab_target_appmodule_notified = False
        if _alt_tab_state is not None and not _gesture_is_modifier_only(gesture):
            # Let an already-resolved target appModule observe the first real key
            # *before* we destroy the Alt+Tab state. This is required for narrow
            # one-shot behaviors such as suppressing a prompt re-read caused by
            # an immediate PowerShell Up/Down Arrow.
            alt_tab_target_appmodule_notified = (
                _notify_alt_tab_target_appmodule_input_gesture(gesture)
            )
            # Any *non-modifier* input other than another Alt+Tab means the user
            # has moved on. On current Windows/NVDA builds the physical Left Alt
            # release can also reach decide_executeGesture; it must never tear
            # down the protected title/focus transaction. Alt release itself is
            # already handled by _alt_tab_poll_alt/_alt_tab_on_alt_release.
            _abort_alt_tab_for_user_input(gesture_reason)

        if _window_focus_state is not None and not _gesture_is_modifier_only(gesture):
            _abort_window_focus_for_user_input(gesture_reason)

        if _is_minitray_command_gesture(gesture):
            if _is_single_hide_gesture(gesture):
                _supersede_minitray_hide_for_shift_escape()
            return True

        # Ordinary user input takes ownership of speech. If a deterministic
        # MiniTray restore is still inside its estimated post-speech protection
        # window, end that guard immediately so the user's next NVDA feedback is
        # never swallowed. No generic focus state is synthesized or redirected.
        if _deterministic_restore_state is not None:
            _finish_deterministic_restore(
                int(_deterministic_restore_state.get("generation", 0)),
                "user input: " + gesture_reason,
            )
        _cancel_minitray_speech_for_user_input(gesture_reason)

        # Give the focused appModule a generic, optional pre-dispatch observation
        # hook. Application-specific behavior (for example shell command redraw
        # recovery) belongs in that appModule, not in this global plugin.
        if not alt_tab_target_appmodule_notified:
            _notify_focused_appmodule_input_gesture(gesture)

        # Preserve the non-focus desktop selection feedback already provided by
        # this plugin.
        gesture_kind = _desktopSelectionGestureKind(gesture)
        if gesture_kind is not None:
            try:
                obj = api.getFocusObject()
                if _isDesktopListItem(obj):
                    was_selected = _desktopItemIsSelected(obj)
                    if gesture_kind == "select" and was_selected:
                        return True
                    core.callLater(
                        DESKTOP_SELECTION_REPORT_RETRY_MS,
                        _reportDesktopSelectionGesture,
                        _desktopObjectKey(obj),
                        was_selected,
                        gesture_kind,
                        0,
                    )
            except Exception:
                log.exception(
                    "conceptSphereQuiet could not schedule desktop selection report"
                )
        return True


    # -- Windows 11 Start-menu speech cleanup (no focus movement)

    def chooseNVDAObjectOverlayClasses(self, obj, clsList):
        if globalVars.appArgs.secure:
            return
        try:
            role = obj.role
        except Exception:
            return
        self._startMenuOverlay(obj, clsList, role)

    def _startMenuOverlay(self, obj, clsList, role):
        """Suppress only redundant Start context/folder ancestor wording."""
        if _appName(obj) not in HOST_APPS:
            return False
        if role in LEAF_ROLES:
            return False
        try:
            if UIA is not None and isinstance(obj, UIA):
                aid = _uiaAutomationId(obj)
                if aid == "StartFolderModal":
                    clsList.insert(0, QuietFolderModal)
                    return True
                if aid == "LevelOneGridView":
                    clsList.insert(0, SilentContainer)
                    return True

            if role != LIST_ROLE:
                return False
            try:
                name = (obj.name or "").strip().lower()
            except Exception:
                name = ""
            if "context menu" in name or "menu" in _ia2class(obj):
                clsList.insert(0, SilentContainer)
                return True
        except Exception:
            pass
        return False

    # -- desktop refresh churn

    def event_menuStart(self, obj, nextHandler):
        if _native_menu_handling_active(obj=obj):
            _yield_native_menu_focus_speech("native menuStart")
        nextHandler()

    def event_nameChange(self, obj, nextHandler):
        if _isDesktopIconView(obj):
            _debugDesktop("silenced nameChange for %r", getattr(obj, "name", None))
            return
        nextHandler()

    def event_reorder(self, obj, nextHandler):
        if _isDesktopIconView(obj):
            _debugDesktop("silenced reorder")
            return
        nextHandler()

    def event_show(self, obj, nextHandler):
        if _isDesktopIconView(obj):
            _debugDesktop("silenced show")
            return
        nextHandler()

    def event_stateChange(self, obj, nextHandler):
        if _isDesktopIconView(obj):
            _debugDesktop("silenced stateChange for %r", getattr(obj, "name", None))
            return
        nextHandler()

    def event_selection(self, obj, nextHandler):
        if _isDesktopIconView(obj):
            _debugDesktop("silenced selection for %r", getattr(obj, "name", None))
            return
        nextHandler()

    def event_selectionAdd(self, obj, nextHandler):
        if _isDesktopIconView(obj):
            _debugDesktop("silenced selectionAdd for %r", getattr(obj, "name", None))
            return
        nextHandler()

    def event_selectionRemove(self, obj, nextHandler):
        if _isDesktopIconView(obj):
            _debugDesktop("silenced selectionRemove for %r", getattr(obj, "name", None))
            return
        nextHandler()

    def event_foreground(self, obj, nextHandler):
        """Observe MiniTray foregrounds and serialize ordinary window activation speech."""
        if _foreground_application_owns_focus_speech(_root_window_handle(obj)):
            _yield_application_focus_speech()
            nextHandler()
            return
        global _last_observed_foreground_hwnd

        # nvda_slave.exe launchNVDA -r can move focus into Explorer's
        # notification area before the old NVDA instance dequeues WM_QUIT.
        # Drop that foreground transition before native tray speech is built.
        if _guard_external_relaunch_tray_focus(obj, "event_foreground"):
            return
        if _suppress_minitray_focus_bridge_event(obj, "foreground"):
            return
        native_dialog_root = _foreground_dialog_event_root(obj, allow_provider=True)
        if native_dialog_root:
            _yield_native_dialog_focus(native_dialog_root)
            nextHandler()
            return
        if _alt_f4_diag_active():
            try:
                hwnd_diag = int(getattr(obj, "windowHandle", 0) or 0)
                root_diag = int(_root_window_handle(obj) or hwnd_diag or 0)
                log.info(
                    "Alt+F4 diagnostic foreground: serial=%s hwnd=%s root=%s "
                    "class=%r role=%r name=%r winTitle=%r",
                    _alt_f4_diag_serial,
                    hwnd_diag,
                    root_diag,
                    getattr(obj, "windowClassName", ""),
                    getattr(obj, "role", None),
                    getattr(obj, "name", None),
                    _window_text(root_diag) if root_diag else "",
                )
            except Exception:
                log.debugWarning("Alt+F4 foreground diagnostic failed", exc_info=True)
        try:
            hwnd = int(_root_window_handle(obj) or 0)
            if not hwnd:
                hwnd = int(getattr(obj, "windowHandle", 0) or 0)
            if not hwnd:
                hwnd = int(winUser.getForegroundWindow() or 0)

            native_restore_handoff = _consume_native_restore_handoff(hwnd)
            restore_state = _restore_transaction_for_hwnd(hwnd)

            if native_restore_handoff:
                det_state = _deterministic_restore_state_for_hwnd(hwnd)
                if det_state is not None:
                    det_state["foreground_seen"] = True
                    if not det_state.get("title"):
                        det_state["title"] = _window_text(hwnd)
                    det_state["title_text"] = det_state.get("title", "")
                    _minitray_native_restore_speak_title(
                        det_state, "restored foreground event"
                    )
                log.info(
                    "Claimed native Alt+Tab-parity MiniTray restore foreground: hwnd=%s title=%r",
                    hwnd,
                    det_state.get("title", "") if det_state else "",
                )
            elif restore_state is not None:
                log.info(
                    "MiniTray restore transaction claimed foreground: "
                    "token=%s hwnd=%s phase=%s",
                    restore_state.get("token"),
                    hwnd,
                    restore_state.get("phase"),
                )
        except Exception:
            log.exception("Unable to observe MiniTray restore foreground transition")

        try:
            observed_hwnd = int(_root_window_handle(obj) or 0)
            if not observed_hwnd:
                observed_hwnd = int(getattr(obj, "windowHandle", 0) or 0)
            if not observed_hwnd:
                observed_hwnd = int(winUser.getForegroundWindow() or 0)
            previous_hwnd = int(_last_observed_foreground_hwnd or 0)
            _last_observed_foreground_hwnd = observed_hwnd
            native_dialog_return = bool(
                previous_hwnd and previous_hwnd == _last_native_dialog_root
            )
            nvda_find_owned = _nvda_find_on_foreground(observed_hwnd)
            find_state = _nvda_find_state
            find_dialog_foreground = bool(
                find_state is not None
                and find_state.get("phase") == "dialog"
                and int(find_state.get("dialog_hwnd", 0) or 0) == observed_hwnd
            )
            defer_alt_f4_real_foreground = _alt_f4_candidate_needs_validation(
                observed_hwnd,
                _alt_f4_orphan_state,
            )
            if not find_dialog_foreground and not defer_alt_f4_real_foreground:
                _remember_last_real_foreground(observed_hwnd, "foreground event")
            ordinary_owned_elsewhere = bool(
                _alt_tab_state is not None
                or _deterministic_restore_state is not None
                or _startup_speech_guard_active()
                or _modal_followup_watch_active()
                or native_dialog_return
                or nvda_find_owned
                or _native_restore_passthrough_active()
                or _restore_transaction_for_hwnd(observed_hwnd) is not None
                or (_quiet_until and time.monotonic() < _quiet_until)
            )
            if _native_nvda_dialog_handling_active(observed_hwnd):
                window_state = _window_focus_state
                if window_state is not None:
                    _window_focus_finish(
                        int(window_state.get("generation", 0) or 0),
                        "native NVDA dialog foreground event",
                    )
            elif (
                observed_hwnd
                and observed_hwnd != previous_hwnd
                and not ordinary_owned_elsewhere
                and _window_focus_target_is_eligible(observed_hwnd)
            ):
                _start_window_focus_transaction(observed_hwnd, "foreground change")
        except Exception:
            log.debugWarning("Unable to arm ordinary window focus transaction", exc_info=True)

        nextHandler()



    def event_focusEntered(self, obj, nextHandler):
        """Reject private MiniTray bridge/background focus ancestry."""
        if _foreground_application_owns_focus_speech(_root_window_handle(obj)):
            _yield_application_focus_speech()
            nextHandler()
            return
        if _suppress_minitray_focus_bridge_event(obj, "focusEntered"):
            return
        if _foreground_dialog_event_root(obj, allow_provider=True):
            nextHandler()
            return
        if _reject_unowned_background_focus_event(obj, "focusEntered"):
            return
        # Remember the target module before ancestry speech starts. NVDA's
        # cached focus can still be Task Switching during these first events.
        state = _alt_tab_state
        if state is not None and state.get("alt_released"):
            try:
                root = int(_root_window_handle(obj) or 0)
                if root and root == int(winUser.getForegroundWindow() or 0) and int(state.get("target_hwnd", 0) or 0) in (0, root):
                    state["focus_app_module"] = getattr(obj, "appModule", None)
            except Exception:
                pass
        # Provider-specific leaf ranking deliberately starts at gainFocus/native
        # speech. focusEntered is ancestry and must not become a candidate itself.
        nextHandler()


    def event_gainFocus(self, obj, nextHandler):
        """MiniTray capture plus duplicate desktop-icon churn suppression only."""
        if _foreground_application_owns_focus_speech(_root_window_handle(obj)):
            _yield_application_focus_speech()
            nextHandler()
            return
        global _desktop_last_focus_key, _desktop_last_focus_input_serial

        # Some tray changes arrive as gainFocus before/without a useful
        # top-level foreground event. Catch the external relaunch here too.
        if _guard_external_relaunch_tray_focus(obj, "event_gainFocus"):
            return
        if _suppress_minitray_focus_bridge_event(obj, "gainFocus"):
            return
        native_dialog_root = _foreground_dialog_event_root(obj, allow_provider=True)
        if native_dialog_root:
            _yield_native_dialog_focus(native_dialog_root)
            nextHandler()
            return
        if _reject_unowned_background_focus_event(obj, "gainFocus"):
            return
        if _alt_f4_diag_active():
            try:
                hwnd_diag = int(getattr(obj, "windowHandle", 0) or 0)
                root_diag = int(_root_window_handle(obj) or hwnd_diag or 0)
                log.info(
                    "Alt+F4 diagnostic gainFocus: serial=%s hwnd=%s root=%s "
                    "class=%r role=%r name=%r winTitle=%r",
                    _alt_f4_diag_serial,
                    hwnd_diag,
                    root_diag,
                    getattr(obj, "windowClassName", ""),
                    getattr(obj, "role", None),
                    getattr(obj, "name", None),
                    _window_text(root_diag) if root_diag else "",
                )
            except Exception:
                log.debugWarning("Alt+F4 gainFocus diagnostic failed", exc_info=True)
        global _desktop_last_spoken_key, _desktop_last_spoken_input_serial

        # Keep popup-chain ownership across same-HWND focus changes. A wizard can
        # replace its property page without changing the top-level HWND, while a
        # button can also briefly move focus before a real child popup appears.
        # Let native NVDA build the focus speech (the active modal guard keeps it
        # quiet), remember the object, and let the poller decide whether this was
        # a changed page, a delayed popup, or merely a focus-only action.
        modal_state = _modal_followup_state
        if modal_state is not None:
            try:
                modal_generation = int(modal_state.get("generation", 0) or 0)
                old_hwnd = int(modal_state.get("old_hwnd", 0) or 0)
                modal_root = int(_root_window_handle(obj) or 0)
                origin_obj = modal_state.get("origin_focus_obj")
            except Exception:
                modal_generation = 0
                old_hwnd = 0
                modal_root = 0
                origin_obj = None
            if old_hwnd and modal_root == old_hwnd and obj is not origin_obj:
                modal_state["same_dialog_focus_obj"] = obj
                modal_state["same_dialog_focus_seen_at"] = time.monotonic()
                log.info(
                    "Popup-chain same-dialog focus buffered for page/popup settle: "
                    "generation=%s hwnd=%s object=%s",
                    modal_generation, old_hwnd, _focus_object_summary(obj),
                )
                nextHandler()
                return

        _notify_appmodule_focus_event(obj, "gainFocus")

        det_state = None
        try:
            root_hwnd = int(_root_window_handle(obj) or 0)
            det_state = _deterministic_restore_state_for_hwnd(root_hwnd)
        except Exception:
            det_state = None

        if det_state is not None and det_state.get("phase") == "capturing":
            try:
                if not _generic_focus_is_container_only(obj):
                    det_state["last_focus_obj"] = obj
                    det_state["last_focus_source"] = "real gainFocus event"
            except Exception:
                pass
            _minitray_native_restore_speak_title(
                det_state, "restored gainFocus event"
            )
            if not det_state.get("appmodule_focus_normalizer_active"):
                _minitray_native_restore_note_focus_event(det_state, obj)
            # Let NVDA build and speak the native focus sequence. The speech
            # hook removes only the already-spoken restored title, exactly like
            # Alt+Tab, and otherwise passes the sequence through unchanged.
            nextHandler()
            return

        if _native_restore_passthrough_active():
            nextHandler()
            return

        window_state = _window_focus_state
        if window_state is not None:
            try:
                target_hwnd = int(window_state.get("target_hwnd", 0) or 0)
                root_hwnd = int(_root_window_handle(obj) or 0)
            except Exception:
                target_hwnd = 0
                root_hwnd = 0
            if target_hwnd and root_hwnd == target_hwnd:
                nextHandler()
                # The native event is allowed to build its own speech first.
                # Afterwards, sample the actual focused object to enrich the
                # generic context+leaf hierarchy (e.g. list -> item or document -> control).
                try:
                    if not _policy_queue_focus_immediately(window_state):
                        _focus_hierarchy_capture_current_object(
                            window_state,
                            source="post-window-gainFocus",
                            expected_generation=int(window_state.get("generation", 0) or 0),
                        )
                    _window_focus_try_deliver(int(window_state.get("generation", 0) or 0))
                except Exception:
                    log.debugWarning("Unable to enrich ordinary window focus hierarchy", exc_info=True)
                try:
                    core.callLater(0, _remember_usable_focus_object, obj, "post-window-gainFocus")
                except Exception:
                    pass
                return

        # Once Alt has been released and the selected application owns the
        # foreground, let NVDA's real gainFocus pipeline run completely
        # untouched. The speech hook removes only exact repeats of the selected
        # task-switcher title (and the attached ``window`` role when present),
        # then passes the remaining native utterance directly to _orig_speak.
        # Do not pre-generate, cache, or
        # reconstruct focus speech here, because doing so can consume provider
        # presentation state and change what native NVDA would have announced.
        alt_state = _alt_tab_state
        if alt_state is not None and alt_state.get("alt_released"):
            try:
                alt_root = int(_root_window_handle(obj) or 0)
                alt_foreground = int(winUser.getForegroundWindow() or 0)
            except Exception:
                alt_root = 0
                alt_foreground = 0
            if alt_root and alt_root == alt_foreground and not _alt_tab_is_switcher_hwnd(alt_foreground):
                generation = int(alt_state.get("generation", 0) or 0)
                if alt_state.get("phase") == "await_initial":
                    _alt_tab_bind_released_foreground_title(
                        alt_state,
                        generation,
                        alt_foreground,
                        source="gainFocus",
                    )

                if _alt_tab_bind_target_identity(
                    alt_state, alt_foreground, "gainFocus"
                ):
                    _alt_tab_reconcile_bound_target_title(
                        alt_state, generation, "gainFocus"
                    )
                target_identity_matches = _alt_tab_target_identity_matches(
                    alt_state, alt_foreground
                )

                selected_norm = _alt_tab_text_norm(alt_state.get("title_text", ""))
                foreground_norm = _alt_tab_text_norm(_window_text(alt_foreground))
                if (
                    selected_norm
                    and foreground_norm != selected_norm
                    and not target_identity_matches
                    and not (
                        alt_state.get("owned_dialog_rebound")
                        and int(alt_state.get("target_hwnd", 0) or 0) == alt_foreground
                    )
                ):
                    _alt_tab_try_rebind_owned_dialog(
                        alt_state,
                        generation,
                        alt_foreground,
                        source="gainFocus",
                    )

                # target_hwnd is authoritative for a mismatched caption only
                # after the owned-dialog relationship has been validated.
                if (
                    not selected_norm
                    or foreground_norm == selected_norm
                    or target_identity_matches
                    or (
                        alt_state.get("owned_dialog_rebound")
                        and int(alt_state.get("target_hwnd", 0) or 0) == alt_foreground
                    )
                ):
                    alt_state["target_hwnd"] = alt_foreground
                    if not int(alt_state.get("target_pid", 0) or 0):
                        alt_state["target_pid"] = int(
                            _window_process_id(alt_foreground) or 0
                        )
                _alt_tab_supersede_stale_appmodule_focus(
                    alt_state, obj, generation
                )
                _native_focus_note_focus_event(alt_state, obj, "alt-tab")
                if not alt_state.get("appmodule_focus_normalizer_active"):
                    if _alt_tab_is_chromium_structural_focus(obj):
                        _alt_tab_arm_structural_focus_settle(alt_state, generation, obj)
                    else:
                        _alt_tab_note_nonstructural_focus_event(alt_state, generation, obj)
                log.info(
                    "Alt+Tab native gainFocus passthrough: generation=%s target=%s object=%s",
                    generation,
                    alt_foreground,
                    _focus_object_summary(obj),
                )
                nextHandler()
                return

        # CRITICAL: do not pre-generate speech for Windows' Alt+Tab list item.
        # _remember_usable_focus_object() calls speech.getObjectSpeech(FOCUS),
        # and the task switcher's row/column metadata is part of NVDA's special
        # first-presentation state.  Consuming that state here causes the real
        # native gainFocus pipeline to produce title-only speech.  Let the
        # task-switcher event pass through completely untouched; our Alt+Tab
        # speech hook will capture the resulting native title+position sequence.
        if _alt_tab_switcher_is_foreground():
            alt_state = _alt_tab_state
            if alt_state is not None:
                try:
                    role = getattr(obj, "role", None)
                    name = (getattr(obj, "name", "") or "").strip()
                except Exception:
                    role, name = None, ""
                if (
                    role == getattr(controlTypes.Role, "LISTITEM", None)
                    and _alt_tab_title_text_is_plausible(name)
                ):
                    alt_state["switcher_title_hint"] = name
                    log.info(
                        "Cached Alt+Tab selected title from task-switcher focus object: "
                        "generation=%s title=%r",
                        int(alt_state.get("generation", 0) or 0), name,
                    )
            log.info(
                "Alt+Tab task-switcher gainFocus bypassed pre-speech focus cache: "
                "generation=%s phase=%s object=%s",
                int((_alt_tab_state or {}).get("generation", 0) or 0),
                (_alt_tab_state or {}).get("phase", ""),
                _focus_object_summary(obj),
            )
            nextHandler()
            return

        # Passive focus memory is retained solely so a later MiniTray hide or
        # restore can identify the last real child control for that window.
        try:
            _remember_usable_focus_object(obj, source="gainFocus")
            root_hwnd = int(_root_window_handle(obj) or 0)
            restore_state = _restore_transaction_for_hwnd(root_hwnd)
            if restore_state is not None:
                if _capture_restore_transaction_focus_from_object(
                    restore_state,
                    obj,
                    "gainFocus",
                ):
                    log.info(
                        "Captured restore focus from gainFocus: token=%s hwnd=%s focus=%s",
                        restore_state.get("token"),
                        root_hwnd,
                        restore_state.get("captured_focus_summary", ""),
                    )
        except Exception:
            log.debugWarning("Unable to cache MiniTray focused control", exc_info=True)

        # OneDrive/Explorer may recreate the same focused desktop LISTITEM and
        # emit duplicate gainFocus while the user has not moved. Suppress only
        # that exact same-icon/no-new-input case. This never redirects focus.
        try:
            if _isDesktopIconView(obj):
                if obj.role == LISTITEM_ROLE:
                    key = _desktopObjectKey(obj)
                    if (
                        key == _desktop_last_focus_key
                        and _desktop_input_serial == _desktop_last_focus_input_serial
                    ):
                        _debugDesktop(
                            "silenced duplicate gainFocus for %r",
                            getattr(obj, "name", None),
                        )
                        return
                    _desktop_last_focus_key = key
                    _desktop_last_focus_input_serial = _desktop_input_serial
            else:
                _desktop_last_focus_key = None
                _desktop_last_focus_input_serial = -1
                _desktop_last_spoken_key = None
                _desktop_last_spoken_input_serial = -1
        except Exception:
            log.exception("conceptSphereQuiet desktop gainFocus guard failed")

        # Terminal object repair remains only when it was created by MiniTray's
        # explicit restore compatibility path.
        try:
            foreground_hwnd = int(winUser.getForegroundWindow() or 0)
            rec = _recovered_terminal_objects.get(foreground_hwnd)
            if rec and not _is_terminal_object(obj):
                root_hwnd = _root_window_handle(obj)
                if not root_hwnd or root_hwnd == foreground_hwnd:
                    core.callLater(
                        0,
                        _repair_terminal_text_area,
                        foreground_hwnd,
                        rec.get("pid", 0),
                        0,
                    )
                    return
        except Exception:
            log.exception("MiniTray terminal restore focus redirection failed")

        nextHandler()
        try:
            _focus_hierarchy_cache_current_focus_tree("ordinary gainFocus")
        except Exception:
            log.debugWarning("Unable to cache ordinary focus descendant tree", exc_info=True)


    # -- scripts

    @script(
        description="Report quiet-window status",
    )
    def script_quietStatus(self, gesture):
        global _quiet_until
        remaining = _quiet_until - time.monotonic() if _quiet_until else 0
        if remaining > 0:
            _quiet_until = 0.0                  # also an escape hatch
            ui.message("Quiet window cleared, had %d milliseconds left"
                       % int(remaining * 1000))
        else:
            ui.message("ConceptSphere quiet plugin loaded, not currently quiet")


_dialog_role_cache = None


_dialog_role_cache_generation = 0


def _invalidate_dialog_role_cache(event_name, obj):
    """Drop the foreground classification when focus or its window changes."""
    global _dialog_role_cache, _dialog_role_cache_generation
    if event_name in {"foreground", "gainFocus", "loseFocus", "focusExited"}:
        _dialog_role_cache = None
        _dialog_role_cache_generation += 1
        return
    cached = _dialog_role_cache
    if cached is None or event_name not in {
        "show", "hide", "destroy", "stateChange", "nameChange", "reorder",
    }:
        return
    try:
        # Chromium document mutations use a child renderer HWND. Only changes
        # on the classified top-level window can invalidate its dialog role.
        changed_hwnd = int(getattr(obj, "windowHandle", 0) or 0)
    except Exception:
        changed_hwnd = 0
    if changed_hwnd == cached[0][0]:
        _dialog_role_cache = None
        _dialog_role_cache_generation += 1
