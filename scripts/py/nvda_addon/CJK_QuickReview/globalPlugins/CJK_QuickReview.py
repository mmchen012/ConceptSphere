######################################################################################################################################################
"""
CJKQuickReview.py
Last modified: 2026/10/12
"""

import addonHandler
import api
import braille
from braille import BrailleHandler, handler, TextInfoRegion
import characterProcessing
import config
import core
import controlTypes
import inputCore
import speech as speechPackage
import globalPluginHandler
import keyboardHandler
from languageHandler import getLanguage
from logHandler import log
from NVDAObjects.inputComposition import InputComposition, calculateInsertedChars
from NVDAObjects.IAccessible.chromium import Editor as ChromiumEditor
import queueHandler
import scriptHandler
from scriptHandler import getLastScriptRepeatCount, script
from speech import getCurrentLanguage, LANGS_WITH_CONJUNCT_CHARS, speech
from speech.commands import EndUtteranceCommand, LangChangeCommand
try:
	from speech.extensions import filter_speechSequence as _speechSequenceFilter
except ImportError:
	# NVDA versions predating the speech-sequence filter keep the legacy
	# speech.speak wrapper below. Current NVDA releases use the extension point.
	_speechSequenceFilter = None
import synthDriverHandler
import textInfos
import ui
from utils.security import objectBelowLockScreenAndWindowsIsLocked

import re
import sys
import time
from typing import (
	Generator,
	Optional,
)

addonHandler.initTranslation()

ADDON_SUMMARY = addonHandler.getCodeAddon().manifest["summary"]

config.conf.spec["CJKQuickReview"] = {
	"speechReview": "string(default=On)",
	"brailleReview": "string(default=On)",
}

CJK = {}

# ---------------------------------------------------------------------------
# IME Space / Backspace speech repair
#
# Microsoft Bopomofo and other CJK IMEs temporarily move NVDA onto an
# InputComposition object.  In that state an ordinary Space may be exposed as
# the word "blank", and Backspace can likewise produce "blank" instead of the
# character removed from the composition.  Keep this policy in CJK QuickReview
# so the composition text and its speech repair have one owner.
IME_SPACE_ECHO_WINDOW_MS = 260
IME_SPACE_FALLBACK_DELAY_MS = 90
IME_BACKSPACE_ECHO_WINDOW_MS = 360
IME_BACKSPACE_FALLBACK_DELAY_MS = 105

_imeOrigSpeak = None
_imeSpeechFilterInstalled = False
_imeSpeechFilterBypassDepth = 0
_imeRepairGeneration = 0


class CjkChromiumCaret(ChromiumEditor):
	"""Wait for the real IA2 caret instead of an early Chromium caret event.

	After IME commit, Chromium can queue a caret event while its text provider
	still returns the previous position. NVDA's native bookmark polling handles
	that race without sending another key or changing the application's caret.
	"""
	caretMovementDetectionUsesEvents = False


def _resetImeSpeechState():
	CJK["imeSpaceAt"] = 0.0
	CJK["imeSpaceSerial"] = int(CJK.get("imeSpaceSerial", 0)) + 1
	CJK["imeSpaceFocusObject"] = None
	CJK["imeBackspaceAt"] = 0.0
	CJK["imeBackspaceSerial"] = int(CJK.get("imeBackspaceSerial", 0)) + 1
	CJK["imeBackspaceFocusObject"] = None
	CJK["imeBackspaceFeedbackSeen"] = False
	CJK["imeBackspaceDeletedText"] = None
	CJK["imeBackspaceSpokenText"] = None
	CJK["imeBackspaceDeferredBlank"] = False
	CJK["imeBackspacePreCompositionKey"] = None
	CJK["imeBackspacePreCompositionText"] = ""
	CJK["imeBackspacePreSelection"] = None
	CJK["imeBackspaceAtStart"] = False
	CJK["imeActiveCompositionKey"] = None
	CJK["imeCompositionText"] = {}
	CJK["imeCompositionObject"] = None
	CJK["imeCompositionSerial"] = int(CJK.get("imeCompositionSerial", 0)) + 1
	CJK["imeFocusObject"] = None
	CJK["imeFocusSerial"] = int(CJK.get("imeFocusSerial", 0)) + 1


def _plainSpeechStrings(sequence):
	try:
		return [item.strip() for item in sequence if isinstance(item, str) and item.strip()]
	except Exception:
		return []


def _focusSummary(obj):
	if obj is None:
		return "None"
	try:
		return (
			f"{type(obj).__name__}(role={getattr(obj, 'role', None)!r}, "
			f"hwnd={getattr(obj, 'windowHandle', None)!r}, "
			f"pid={getattr(obj, 'processID', None)!r}, "
			f"class={getattr(obj, 'windowClassName', None)!r}, "
			f"name={getattr(obj, 'name', None)!r})"
		)
	except Exception:
		return repr(obj)


def _isInputCompositionObject(obj):
	return isinstance(obj, InputComposition)


def _isEditableTextFocus(obj):
	if obj is None or _isInputCompositionObject(obj):
		return False
	try:
		if hasattr(obj, "hasFocus") and not bool(obj.hasFocus):
			return False
	except Exception:
		pass

	role = None
	try:
		role = obj.role
	except Exception:
		pass
	editableRoles = set()
	for roleName in ("EDITABLETEXT", "EDIT", "TERMINAL"):
		value = getattr(controlTypes.Role, roleName, None)
		if value is not None:
			editableRoles.add(value)
	legacyEditable = getattr(controlTypes, "ROLE_EDITABLETEXT", None)
	if legacyEditable is not None:
		editableRoles.add(legacyEditable)
	if role in editableRoles:
		return True

	editableState = getattr(controlTypes.State, "EDITABLE", None)
	try:
		states = obj.states or set()
	except Exception:
		states = set()
	if editableState is not None and editableState in states:
		return True

	try:
		className = str(getattr(obj, "windowClassName", "") or "").casefold()
	except Exception:
		className = ""
	return (
		className.startswith("scintilla") or "richedit" in className
	) and bool(getattr(obj, "isFocusable", True))


def _typedCharacterEchoEnabled():
	try:
		value = config.conf["keyboard"]["speakTypedCharacters"]
	except Exception:
		return True
	try:
		return int(value) != 0
	except Exception:
		return bool(value)


def _normalizedGestureKeys(gesture):
	try:
		identifiers = getattr(gesture, "identifiers", None) or ()
		for identifier in identifiers:
			identifier = str(identifier)
			if ":" not in identifier:
				continue
			keyPart = identifier.rsplit(":", 1)[-1].casefold()
			keyPart = keyPart.replace("ctrl", "control").replace(" ", "")
			parts = [part for part in keyPart.split("+") if part]
			if parts:
				return frozenset(parts)
	except Exception:
		pass
	try:
		keys = {
			str(item).casefold().replace("ctrl", "control")
			for item in (getattr(gesture, "modifierNames", ()) or ())
		}
		mainKey = str(getattr(gesture, "mainKeyName", "") or "").casefold()
		if mainKey:
			keys.add(mainKey)
		return frozenset(keys)
	except Exception:
		return frozenset()


def _gestureIsModifierOnly(gesture):
	keys = _normalizedGestureKeys(gesture)
	if not keys:
		return False
	modifiers = {
		"alt", "shift", "control", "windows", "win",
		"leftalt", "rightalt", "leftshift", "rightshift",
		"leftcontrol", "rightcontrol", "leftwindows", "rightwindows",
	}
	return all(key in modifiers for key in keys)


def _normalizeImeCompositionText(text):
	"""Remove NVDA/IME-only composition padding without touching real spaces.

	Microsoft Bopomofo may expose U+3000 IDEOGRAPHIC SPACE as a sentinel at
	the composition boundary.  CJK QuickReview's original reportNewText logic
	already strips this sentinel before calculating inserted text.  Keep the
	Backspace history on the same normalized representation so the sentinel
	never becomes a phantom deletable character.
	"""
	return (text or "").strip("\u3000")


def _compositionKey(obj):
	# Browser edit fields can share a process and HWND. A composition belongs
	# to one proxy instance; retain that instance while its cache is live.
	return id(obj)


def _imeFieldOwner(obj):
	if _isInputCompositionObject(obj):
		try:
			return obj.parent
		except Exception:
			return None
	return obj if _isEditableTextFocus(obj) else None


def _sameImeField(first, second):
	if first is None or second is None:
		return False
	if first is second:
		return True
	firstOwner = _imeFieldOwner(first)
	secondOwner = _imeFieldOwner(second)
	if firstOwner is None or secondOwner is None:
		return False
	if firstOwner is secondOwner:
		return True
	try:
		# NVDA's provider-specific equality distinguishes accessibility objects
		# within one HWND. Never substitute a window-only comparison here.
		return bool(firstOwner == secondOwner)
	except Exception:
		return False


def _clearImeCompositionCache():
	CJK["imeCompositionText"] = {}
	CJK["imeActiveCompositionKey"] = None
	CJK["imeCompositionObject"] = None


def _syncImeFocus():
	"""Invalidate field-owned state on the main thread, before any speech."""
	try:
		focusObj = api.getFocusObject()
	except Exception:
		focusObj = None
	previous = CJK.get("imeFocusObject")
	if focusObj is previous:
		return focusObj
	if not _sameImeField(previous, focusObj):
		_resetImeSpeechState()
	elif CJK.get("imeCompositionObject") is not focusObj:
		# Returning to the editor commits/ends the live composition. An already
		# pressed Backspace keeps only its short-lived, field-checked snapshot.
		_clearImeCompositionCache()
	CJK["imeFocusObject"] = focusObj
	return focusObj


def _imeCandidateMatchesFocus(kind, focusObj):
	origin = CJK.get("ime%sFocusObject" % kind)
	if origin is None or CJK.get("ime%sFocusSerial" % kind) != CJK.get("imeFocusSerial"):
		return False
	if _isInputCompositionObject(focusObj) and _isInputCompositionObject(origin) and focusObj is not origin:
		return False
	return _sameImeField(origin, focusObj) and (
		_isInputCompositionObject(focusObj) or _isEditableTextFocus(focusObj)
	)


def _deliverImeCompositionSpeech(origin, focusSerial, compositionSerial, inputSerial, repairGeneration, callback, text, **kwargs):
	if repairGeneration != _imeRepairGeneration or not CJK.get("imePluginActive"):
		return
	if inputSerial != CJK.get("imeInputSerial"):
		return
	focusObj = _syncImeFocus()
	if focusSerial != CJK.get("imeFocusSerial") or compositionSerial != CJK.get("imeCompositionSerial"):
		return
	if _isInputCompositionObject(focusObj) and focusObj is not origin:
		return
	if _sameImeField(origin, focusObj):
		callback(text, **kwargs)


def _deletedCharacterToken(text):
	if not text:
		return None
	# The snapshot already contains the character immediately left of the caret.
	char = text[-1]
	return "space" if char.isspace() else char


def _deletedSpeechText(text):
	token = _deletedCharacterToken(text)
	if token is None or token == "space":
		return token
	char = token

	# Reuse CJK QuickReview's normal speech-review dictionary for deleted CJK
	# characters. This keeps Backspace consistent with character review: e.g.
	# 天 -> "天 天地" and 金 -> "金 黃金" when speech review is enabled.
	try:
		if config.conf["CJKQuickReview"]["speechReview"] == "On" and not isAlphanumeric(char):
			reviewText = speechReview_getCharacterDescription(CJK.get("locale") or getLanguage(), char)
			if reviewText:
				return reviewText
	except Exception:
		log.debugWarning("Unable to build CJK Backspace character review", exc_info=True)

	try:
		return characterProcessing.processSpeechSymbol(CJK.get("locale") or getLanguage(), char)
	except Exception:
		return char


def _clearImeSpaceCandidate():
	CJK["imeSpaceAt"] = 0.0
	CJK["imeSpaceFocusObject"] = None


def _clearImeBackspaceCandidate():
	CJK["imeBackspaceAt"] = 0.0
	CJK["imeBackspaceFocusObject"] = None
	CJK["imeBackspaceFeedbackSeen"] = False
	CJK["imeBackspaceDeletedText"] = None
	CJK["imeBackspaceSpokenText"] = None
	CJK["imeBackspaceDeferredBlank"] = False
	CJK["imeBackspacePreCompositionKey"] = None
	CJK["imeBackspacePreCompositionText"] = ""
	CJK["imeBackspacePreSelection"] = None
	CJK["imeBackspaceAtStart"] = False


def _replaceExactBlank(sequence, replacementText):
	replacement = list(sequence)
	for index, item in enumerate(replacement):
		if isinstance(item, str) and item.strip().casefold() == "blank":
			replacement[index] = replacementText
			break
	return replacement


def _replaceExactSpeechText(sequence, expectedText, replacementText):
	"""Replace one exact native speech string while preserving speech commands."""
	replacement = list(sequence)
	for index, item in enumerate(replacement):
		if isinstance(item, str) and item.strip() == expectedText:
			replacement[index] = replacementText
			break
	return replacement


def _snapshotImeBackspaceTarget(obj):
	"""Read only NVDA's Python IME state; never query a provider from a hook.

	The reading string and the composition string have independent carets. Use
	the active one and map its offsets when stripping the IME's U+3000 padding.
	An unknown offset or a selection is left to native NVDA feedback.
	"""
	state = vars(obj)
	reading = bool(state.get("isReading", False))
	rawText = state.get("readingString" if reading else "compositionString", "") or ""
	selection = state.get("readingSelectionOffsets" if reading else "compositionSelectionOffsets", (0, 0))
	text = _normalizeImeCompositionText(rawText)
	try:
		start, end = selection
		if not isinstance(start, int) or not isinstance(end, int) or not 0 <= start <= end <= len(rawText):
			return text, None, None
	except (TypeError, ValueError):
		return text, None, None
	padding = len(rawText) - len(rawText.lstrip("\u3000"))
	start = min(len(text), max(0, start - padding))
	end = min(len(text), max(0, end - padding))
	if start != end:
		return text, (start, end), None
	return text, (start, end), text[start - 1:start] if start else None


def _callImeOriginalSpeak(sequence, *args, **kwargs):
	"""Speak without re-running this add-on's IME speech normalization.

	On current NVDA releases, normalization is installed through
	``filter_speechSequence``. Fallback speech still goes through the normal
	public speech path (including other add-ons such as conceptSphereTools), but
	the depth guard prevents this filter from consuming its own fallback.
	"""
	global _imeSpeechFilterBypassDepth
	if _imeSpeechFilterInstalled:
		_imeSpeechFilterBypassDepth += 1
		try:
			return speechPackage.speak(sequence, *args, **kwargs)
		finally:
			_imeSpeechFilterBypassDepth = max(0, _imeSpeechFilterBypassDepth - 1)
	if _imeOrigSpeak is not None:
		return _imeOrigSpeak(sequence, *args, **kwargs)
	return speech.speak(sequence, *args, **kwargs)


def _deliverImeSpaceFallback(serial):
	focusObj = _syncImeFocus()
	if serial != CJK.get("imeSpaceSerial"):
		return
	if not _imeCandidateMatchesFocus("Space", focusObj):
		_clearImeSpaceCandidate()
		return
	candidateAt = float(CJK.get("imeSpaceAt") or 0.0)
	if not candidateAt:
		return
	ageMs = (time.monotonic() - candidateAt) * 1000.0
	if ageMs < 0 or ageMs > IME_SPACE_ECHO_WINDOW_MS:
		_clearImeSpaceCandidate()
		return
	if not _typedCharacterEchoEnabled():
		_clearImeSpaceCandidate()
		return
	# Never synthesize fallback speech while the IME composition proxy is still
	# active. Candidate selection/commit speech remains owned by the IME.
	if not _isEditableTextFocus(focusObj):
		_clearImeSpaceCandidate()
		return
	_clearImeSpaceCandidate()
	_callImeOriginalSpeak(["space"])
	log.info(
		"CJK QuickReview delivered post-composition Space fallback: ageMs=%.1f focus=%s",
		ageMs,
		_focusSummary(focusObj),
	)


def _deliverImeBackspaceFallback(serial):
	focusObj = _syncImeFocus()
	if serial != CJK.get("imeBackspaceSerial"):
		return
	if not _imeCandidateMatchesFocus("Backspace", focusObj):
		_clearImeBackspaceCandidate()
		return
	candidateAt = float(CJK.get("imeBackspaceAt") or 0.0)
	if not candidateAt or CJK.get("imeBackspaceFeedbackSeen"):
		return
	ageMs = (time.monotonic() - candidateAt) * 1000.0
	if ageMs < 0 or ageMs > IME_BACKSPACE_ECHO_WINDOW_MS:
		_clearImeBackspaceCandidate()
		return
	if not _typedCharacterEchoEnabled():
		_clearImeBackspaceCandidate()
		return
	deletedSource = CJK.get("imeBackspaceDeletedText")
	deletedText = _deletedSpeechText(deletedSource)
	if deletedText is None:
		if CJK.get("imeBackspaceAtStart"):
			# The native snapshot has no composition character left of the caret.
			deletedText = "blank"
		elif CJK.get("imeBackspaceDeferredBlank"):
			deletedText = "blank"
		else:
			return
	CJK["imeBackspaceFeedbackSeen"] = True
	CJK["imeBackspaceSpokenText"] = deletedText
	_callImeOriginalSpeak([deletedText])
	log.info(
		"CJK QuickReview delivered Backspace fallback: deleted=%r ageMs=%.1f",
		deletedText,
		ageMs,
	)


def _recordImeSpeechGesture(gesture):
	if not CJK.get("imePluginActive"):
		return True
	keys = _normalizedGestureKeys(gesture)
	if keys and not _gestureIsModifierOnly(gesture):
		CJK["imeInputSerial"] = int(CJK.get("imeInputSerial", 0)) + 1
	# getFocusObject returns NVDA's cached Python reference. Do not read provider
	# properties, parents, or object equality from the input-hook thread.
	try:
		focusObj = api.getFocusObject()
	except Exception:
		focusObj = None
	if CJK.get("imeCompositionObject") is not focusObj:
		_clearImeCompositionCache()
	if keys == frozenset({"space"}):
		_clearImeBackspaceCandidate()
		CJK["imeSpaceSerial"] = int(CJK.get("imeSpaceSerial", 0)) + 1
		serial = CJK["imeSpaceSerial"]
		CJK["imeSpaceAt"] = time.monotonic()
		CJK["imeSpaceFocusObject"] = focusObj
		CJK["imeSpaceFocusSerial"] = CJK.get("imeFocusSerial")
		core.callLater(IME_SPACE_FALLBACK_DELAY_MS, _deliverImeSpaceFallback, serial)
		return True

	if keys == frozenset({"backspace"}):
		_clearImeSpaceCandidate()
		_clearImeBackspaceCandidate()
		if not _isInputCompositionObject(focusObj):
			# Native editors own ordinary deletion feedback. In particular, never
			# synthesize a cached CJK character (or blank) in another control.
			return True
		compositionText, selection, deletedText = _snapshotImeBackspaceTarget(focusObj)
		if selection is None or selection[0] != selection[1]:
			return True
		CJK["imeBackspaceSerial"] = int(CJK.get("imeBackspaceSerial", 0)) + 1
		serial = CJK["imeBackspaceSerial"]
		CJK["imeBackspaceAt"] = time.monotonic()
		CJK["imeBackspaceFocusObject"] = focusObj
		CJK["imeBackspaceFocusSerial"] = CJK.get("imeFocusSerial")
		CJK["imeBackspaceFeedbackSeen"] = False
		CJK["imeBackspaceSpokenText"] = None
		CJK["imeBackspaceDeferredBlank"] = False

		# Text-change history cannot identify a caret-only move. Snapshot NVDA's
		# current text AND offsets, not our last text-change cache.
		CJK["imeBackspacePreCompositionKey"] = _compositionKey(focusObj)
		CJK["imeBackspacePreCompositionText"] = compositionText
		CJK["imeBackspacePreSelection"] = selection
		CJK["imeBackspaceAtStart"] = selection[0] == 0
		CJK["imeBackspaceDeletedText"] = deletedText
		if compositionText:
			log.info(
				"CJK QuickReview snapshotted IME Backspace caret: offset=%d length=%d deleted=%r",
				selection[0], len(compositionText), _deletedCharacterToken(deletedText),
			)

		core.callLater(IME_BACKSPACE_FALLBACK_DELAY_MS, _deliverImeBackspaceFallback, serial)
		return True

	if keys and not _gestureIsModifierOnly(gesture):
		_clearImeSpaceCandidate()
		_clearImeBackspaceCandidate()

	# decide_executeGesture is a decision point: False/None consumes the gesture.
	# This observer is diagnostic/state-only and must always allow normal input.
	return True


def _noteImeCompositionUpdate(obj, oldText, newText, backspaceSerial):
	"""Track composition changes and return True when Backspace owns this update.

	A Bopomofo Backspace may both remove a character and replace the remaining
	composition text (for example ``今天`` -> ``金``).  Once that transition has
	been identified as belonging to the current physical Backspace, the deletion
	review path is the sole speech owner for this update.  The normal composition
	insert/replacement speech must not also review ``newText``.
	"""
	if _syncImeFocus() is not obj:
		return False
	if CJK.get("imeCompositionObject") is not obj:
		_clearImeCompositionCache()
		CJK["imeCompositionObject"] = obj
		CJK["imeCompositionSerial"] = int(CJK.get("imeCompositionSerial", 0)) + 1
	key = _compositionKey(obj)
	rawOldText = oldText or ""
	rawNewText = newText or ""
	oldText = _normalizeImeCompositionText(rawOldText)
	newText = _normalizeImeCompositionText(rawNewText)

	compositionText = CJK.setdefault("imeCompositionText", {})
	if newText:
		compositionText[key] = newText
		CJK["imeActiveCompositionKey"] = key
	else:
		# Empty normalized composition means there is no real character left.
		# Drop the cache entry immediately so U+3000 padding or a final empty IME
		# report cannot survive as a phantom character at column 0.  The current
		# Backspace transaction already owns an independent pre-keydown snapshot.
		compositionText.pop(key, None)
		if CJK.get("imeActiveCompositionKey") == key:
			CJK["imeActiveCompositionKey"] = None

	if (rawOldText != oldText or rawNewText != newText) and ("\u3000" in rawOldText or "\u3000" in rawNewText):
		log.info(
			"CJK QuickReview ignored IME U+3000 composition padding: old=%r new=%r normalizedOld=%r normalizedNew=%r",
			rawOldText,
			rawNewText,
			oldText,
			newText,
		)

	candidateAt = float(CJK.get("imeBackspaceAt") or 0.0)
	if backspaceSerial != CJK.get("imeBackspaceSerial") or not candidateAt or not _imeCandidateMatchesFocus("Backspace", obj):
		return False
	ageMs = (time.monotonic() - candidateAt) * 1000.0
	if ageMs < 0 or ageMs > IME_BACKSPACE_ECHO_WINDOW_MS:
		_clearImeBackspaceCandidate()
		return False

	# A reading-string callback must not overwrite a composition-string target
	# (or vice versa). A no-change caret update is not a deletion either.
	if oldText == newText or oldText != CJK.get("imeBackspacePreCompositionText"):
		return False
	deleted = CJK.get("imeBackspaceDeletedText")
	if not deleted or CJK.get("imeBackspaceAtStart"):
		return False

	CJK["imeBackspaceDeletedText"] = deleted
	log.info(
		"CJK QuickReview captured composition Backspace deletion: deleted=%r old=%r new=%r",
		_deletedCharacterToken(deleted),
		oldText,
		newText,
	)
	return True


def _normalizeImeBackspaceSpeech(sequence):
	focusObj = _syncImeFocus()
	candidateAt = float(CJK.get("imeBackspaceAt") or 0.0)
	if not candidateAt:
		return (False, None)
	if not _imeCandidateMatchesFocus("Backspace", focusObj):
		_clearImeBackspaceCandidate()
		return (False, None)
	ageMs = (time.monotonic() - candidateAt) * 1000.0
	if ageMs < 0 or ageMs > IME_BACKSPACE_ECHO_WINDOW_MS:
		_clearImeBackspaceCandidate()
		return (False, None)

	strings = _plainSpeechStrings(sequence)
	if not strings:
		return (False, None)
	if len(strings) != 1:
		return (False, None)

	spoken = strings[0]
	deletedSource = CJK.get("imeBackspaceDeletedText")
	deletedToken = _deletedCharacterToken(deletedSource)
	deletedText = _deletedSpeechText(deletedSource)

	if spoken.casefold() == "blank":
		if CJK.get("imeBackspaceFeedbackSeen"):
			log.info("CJK QuickReview suppressed duplicate Backspace blank: ageMs=%.1f", ageMs)
			return (True, None)

		if deletedText is None and _isInputCompositionObject(focusObj):
			if CJK.get("imeBackspaceAtStart"):
				# There is no composition character to the left of this caret.
				# Let NVDA's truthful boundary feedback through immediately instead of
				# swallowing it while waiting for an IME update that will never contain
				# a real deleted character.
				CJK["imeBackspaceFeedbackSeen"] = True
				CJK["imeBackspaceSpokenText"] = "blank"
				log.info("CJK QuickReview passed Backspace boundary blank: ageMs=%.1f", ageMs)
				return (False, None)

			# The IME often emits the caret "blank" before reportNewText exposes the
			# actual old/new composition strings. Defer instead of mislabeling a CJK
			# deletion such as 天 as a space.
			CJK["imeBackspaceDeferredBlank"] = True
			return (True, None)
		if deletedText is None:
			# Outside an InputComposition proxy, keep NVDA's exact blank rather than
			# inventing a space when no deleted character can be established.
			CJK["imeBackspaceFeedbackSeen"] = True
			CJK["imeBackspaceSpokenText"] = "blank"
			return (False, None)

		CJK["imeBackspaceFeedbackSeen"] = True
		CJK["imeBackspaceSpokenText"] = deletedText
		log.info(
			"CJK QuickReview normalized Backspace: blank -> %r ageMs=%.1f composition=%s",
			deletedText,
			ageMs,
			_isInputCompositionObject(focusObj),
		)
		return (True, _replaceExactBlank(sequence, deletedText))

	if CJK.get("imeBackspaceFeedbackSeen"):
		previous = CJK.get("imeBackspaceSpokenText")
		if previous and spoken in (previous, deletedToken, deletedText):
			return (True, None)
		return (False, None)

	# NVDA/Bopomofo sometimes reports the raw deleted CJK character instead of
	# "blank".  Backspace should still use Quick Review's character description
	# (e.g. 今 -> "今 今天"), not silently fall back to the bare character.
	if deletedText is not None and deletedToken is not None:
		if spoken == deletedText:
			CJK["imeBackspaceFeedbackSeen"] = True
			CJK["imeBackspaceSpokenText"] = deletedText
			return (False, None)
		if spoken == deletedToken:
			CJK["imeBackspaceFeedbackSeen"] = True
			CJK["imeBackspaceSpokenText"] = deletedText
			if deletedText != spoken:
				log.info(
					"CJK QuickReview expanded Backspace character review: %r -> %r ageMs=%.1f",
					spoken,
					deletedText,
					ageMs,
				)
				return (True, _replaceExactSpeechText(sequence, spoken, deletedText))
			return (False, None)

	CJK["imeBackspaceFeedbackSeen"] = True
	CJK["imeBackspaceSpokenText"] = spoken
	return (False, None)


def _normalizeImeSpaceSpeech(sequence):
	focusObj = _syncImeFocus()
	candidateAt = float(CJK.get("imeSpaceAt") or 0.0)
	if not candidateAt:
		return None
	if not _imeCandidateMatchesFocus("Space", focusObj):
		_clearImeSpaceCandidate()
		return None
	ageMs = (time.monotonic() - candidateAt) * 1000.0
	if ageMs < 0 or ageMs > IME_SPACE_ECHO_WINDOW_MS:
		_clearImeSpaceCandidate()
		return None

	strings = _plainSpeechStrings(sequence)
	if not strings:
		return None
	validContext = _isEditableTextFocus(focusObj) or _isInputCompositionObject(focusObj)
	if len(strings) == 1 and strings[0].casefold() == "blank" and validContext:
		_clearImeSpaceCandidate()
		log.info(
			"CJK QuickReview normalized Space: blank -> space ageMs=%.1f composition=%s",
			ageMs,
			_isInputCompositionObject(focusObj),
		)
		return _replaceExactBlank(sequence, "space")

	_clearImeSpaceCandidate()
	return None


def _imeSpeechSequenceFilter(sequence):
	"""Normalize IME Space/Backspace speech without replacing ``speech.speak``.

	NVDA's speech-sequence filter is the correct interception point for changing
	a sequence that is already being spoken. Keeping ``speech.speak`` itself
	untouched is important for queued callbacks and third-party speech producers,
	which may retain or schedule that callable independently.
	"""
	if _imeSpeechFilterBypassDepth > 0:
		return sequence

	backspaceHandled, backspaceReplacement = _normalizeImeBackspaceSpeech(sequence)
	if backspaceHandled:
		return [] if backspaceReplacement is None else backspaceReplacement

	spaceReplacement = _normalizeImeSpaceSpeech(sequence)
	if spaceReplacement is not None:
		return spaceReplacement

	return sequence


def _installImeSpeechRepair():
	"""Install the safest available IME speech interception mechanism."""
	global _imeSpeechFilterInstalled
	if _speechSequenceFilter is not None:
		_speechSequenceFilter.register(_imeSpeechSequenceFilter)
		_imeSpeechFilterInstalled = True
		log.info(
			"CJK QuickReview IME speech repair using NVDA speech-sequence filter "
			"(speech.speak remains native/wrapper-owned)"
		)
		return
	_installImeSpeakHook()
	log.info("CJK QuickReview IME speech repair using legacy speech.speak wrapper")


def _removeImeSpeechRepair():
	global _imeSpeechFilterInstalled
	if _imeSpeechFilterInstalled and _speechSequenceFilter is not None:
		try:
			_speechSequenceFilter.unregister(_imeSpeechSequenceFilter)
		except Exception:
			log.debugWarning(
				"Unable to unregister CJK QuickReview IME speech-sequence filter",
				exc_info=True,
			)
		_imeSpeechFilterInstalled = False
		return
	_removeImeSpeakHook()


def _imeSpeak(sequence, *args, **kwargs):
	backspaceHandled, backspaceReplacement = _normalizeImeBackspaceSpeech(sequence)
	if backspaceHandled:
		if backspaceReplacement is None:
			return None
		return _callImeOriginalSpeak(backspaceReplacement, *args, **kwargs)

	spaceReplacement = _normalizeImeSpaceSpeech(sequence)
	if spaceReplacement is not None:
		return _callImeOriginalSpeak(spaceReplacement, *args, **kwargs)

	return _callImeOriginalSpeak(sequence, *args, **kwargs)


_imeSpeak._cjkQuickReviewImeSpeech = True


def _installImeSpeakHook():
	global _imeOrigSpeak
	current = speechPackage.speak
	if getattr(current, "_cjkQuickReviewImeSpeech", False):
		current = getattr(current, "_cjkQuickReviewOrig", None) or current
	_imeOrigSpeak = current
	_imeSpeak._cjkQuickReviewOrig = current
	speechPackage.speak = _imeSpeak
	try:
		speech.speak = _imeSpeak
	except Exception:
		pass


def _spliceImeSpeakOutOfConceptSphere():
	"""Prevent ConceptSphereTools from restoring a stale CJK wrapper on reload."""
	module = sys.modules.get("globalPlugins.windows_ui_enhancements")
	if module is None or _imeOrigSpeak is None:
		return
	try:
		if getattr(module, "_orig_speak", None) is _imeSpeak:
			module._orig_speak = _imeOrigSpeak
			wrapper = getattr(module, "_speak", None)
			if wrapper is not None:
				wrapper._conceptSphereOrig = _imeOrigSpeak
			log.info("CJK QuickReview detached IME speech wrapper from ConceptSphereTools chain")
	except Exception:
		log.debugWarning("Unable to detach CJK IME speech wrapper from ConceptSphereTools", exc_info=True)


def _removeImeSpeakHook():
	global _imeOrigSpeak
	_spliceImeSpeakOutOfConceptSphere()
	if _imeOrigSpeak is None:
		return
	if speechPackage.speak is _imeSpeak:
		speechPackage.speak = _imeOrigSpeak
	try:
		if speech.speak is _imeSpeak:
			speech.speak = _imeOrigSpeak
	except Exception:
		pass
	_imeOrigSpeak = None

pattern = re.compile("[a-zA-z]")


def isAlphanumeric(char):
	"""
	Checks whether a character is within the ranges a-z and A-Z (capA and cap Z).
	@param char: a given character
	@type char: string
	@return: whether the character is between a and z
	@rtype: boolean
	"""
	try:
		result = pattern.match(char)
		if result:
			return True
		else:
			return False
	except:
		return False


def _getSpellingSpeechWithoutCharMode(
		text: str,
		locale: str,
		useCharacterDescriptions: bool,
		sayCapForCapitals: bool,
		capPitchChange: int,
		beepForCapitals: bool,
		fallbackToCharIfNoDescription: bool = True,
		endsUtterance: bool = True,
) -> Generator[speech.SequenceItemT, None, None]:
	"""
	@param fallbackToCharIfNoDescription: Only applies if useCharacterDescriptions is True.
	If fallbackToCharIfNoDescription is True, and no character description is found,
	the character itself will be announced. Otherwise, nothing will be spoken.
	"""
	
	defaultLanguage=getCurrentLanguage()
	if not locale or (not config.conf['speech']['autoDialectSwitching'] and locale.split('_')[0]==defaultLanguage.split('_')[0]):
		locale=defaultLanguage

	if not text:
		# Translators: This is spoken when NVDA moves to an empty line.
		yield _("blank")
		return
	if not text.isspace():
		text=text.rstrip()

	textLength=len(text)
	localeHasConjuncts = True if locale.split('_',1)[0] in LANGS_WITH_CONJUNCT_CHARS else False
	charDescList = getCharDescListFromText(text,locale) if localeHasConjuncts else text
	for item in charDescList:
		if localeHasConjuncts:
			# item is a tuple containing character and its description
			speakCharAs = item[0]
			charDesc = item[1]
		else:
			charDesc = None
			# item is just a character.
			speakCharAs = item
			if config.conf["CJKQuickReview"]["speechReview"] == "Off" and useCharacterDescriptions:
				charDesc=characterProcessing.getCharacterDescription(locale,speakCharAs.lower())
			else:
				#do not speak character descriptions for alphanumeric characters unless the function is called by the review_currentCharacter method.
				#This is to prevent phonetic spelling of the alphabets when typing, and moving the caret and review cursor.
				if isAlphanumeric(speakCharAs) and not CJK["isReviewCharacter"]:
					#The cursor has moved, so reset the previously stored character.
					#This allows	for a more consistent speech feedback by always speaking the phonetic spelling of alphanumeric characters first after the focus moves.
					CJK["previousCharacter"] = ""
				elif config.conf["CJKQuickReview"]["speechReview"] == "On":
					#Retrieve the character description one at a time.
					charDesc = speechReview_getCharacterDescription(locale, speakCharAs.lower())

			if charDesc and config.conf["CJKQuickReview"]["speechReview"] == "On":
				speakCharAs = "".join(charDesc)
			elif charDesc:
				IDEOGRAPHIC_COMMA = u"\u3001"
				speakCharAs=charDesc[0] if textLength>1 else IDEOGRAPHIC_COMMA.join(charDesc)
			else:
				speakCharAs = characterProcessing.processSpeechSymbol(locale, speakCharAs)

		uppercase=speakCharAs.isupper()
		# if useCharacterDescriptions and charDesc:
			# IDEOGRAPHIC_COMMA = u"\u3001"
			# speakCharAs=charDesc[0] if textLength>1 else IDEOGRAPHIC_COMMA.join(charDesc)
		# elif useCharacterDescriptions and not charDesc and not fallbackToCharIfNoDescription:
			# return None
		# else:
			# speakCharAs=characterProcessing.processSpeechSymbol(locale,speakCharAs)
		if config.conf['speech']['autoLanguageSwitching']:
			yield LangChangeCommand(locale)
		yield from speech._getSpellingCharAddCapNotification(
			speakCharAs,
			uppercase and sayCapForCapitals,
			capPitchChange if uppercase else 0,
			uppercase and beepForCapitals,
		)
		if endsUtterance:
			yield EndUtteranceCommand()


def custom_getSpellingSpeech(
		text: str,
		locale: Optional[str] = None,
		useCharacterDescriptions: bool = False,
		endsUtterance: bool = True,
		useCharMode: bool = True,
) -> Generator[speech.SequenceItemT, None, None]:
	"""Generate spelling speech using NVDA's current public call contract.

	NVDA 2026.2 passes ``endsUtterance=False`` while composing character
	selection announcements such as "x selected". Keep that suffix in the
	same utterance, and retain NVDA's caller-controlled character mode.
	"""
	synth = synthDriverHandler.getSynth()
	synthConfig = config.conf["speech"][synth.name]
	
	if synth.isSupported("pitch"):
		capPitchChange = synthConfig["capPitchChange"]
	else:
		capPitchChange = 0
	seq = _getSpellingSpeechWithoutCharMode(
		text,
		locale,
		useCharacterDescriptions,
		sayCapForCapitals=synthConfig["sayCapForCapitals"],
		capPitchChange=capPitchChange,
		beepForCapitals=synthConfig["beepForCapitals"],
		endsUtterance=endsUtterance,
	)
	if useCharMode and synthConfig["useSpellingFunctionality"]:
		seq = speech._getSpellingSpeechAddCharMode(seq)
	yield from seq


def customer_handlePendingUpdate(self):
	"""When any region is pending an update, updates the region and the braille display.
	"""
	if not self._regionsPendingUpdate:
		return
	try:
		scrollTo: Optional[TextInfoRegion] = None
		self.mainBuffer.saveWindow()
		for region in self._regionsPendingUpdate:
			from treeInterceptorHandler import TreeInterceptor
			if isinstance(region.obj, TreeInterceptor) and not region.obj.isAlive:
				log.debug("Skipping region update for died tree interceptor")
				continue
			try:
				region.update()
			except Exception:
				log.debugWarning(
					f"Region update failed for {region}, object probably died",
					exc_info=True
				)
				continue
			if isinstance(region, TextInfoRegion) and region.pendingCaretUpdate:
				scrollTo = region
				region.pendingCaretUpdate = False
		self.mainBuffer.update()
		self.mainBuffer.restoreWindow()
		if scrollTo is not None:
			self.scrollToCursorOrSelection(scrollTo)
		if self.buffer is self.mainBuffer:
			self.update()
		elif (
			self.buffer is self.messageBuffer
			and keyboardHandler.keyCounter > self._keyCountForLastMessage
		):
			self._dismissMessage()
	finally:
		self._regionsPendingUpdate.clear()

	region = scrollTo if scrollTo else region
	if config.conf["CJKQuickReview"]["brailleReview"] == "Auto" and CJK["previousRawText"] == region.rawText and CJK["previousCursorPos"] != region.cursorPos:
		#The cursor is inside the raw text of the previous region and its position as moved, so display the character descriptions.
		try:
			i = region.cursorPos
			char = region.rawText[int(_(i or 0))]
			charDesc = characterProcessing.getCharacterDescription(CJK["locale"], char.lower())
			BrailleHandler.message(handler, char+" "+" ".join(charDesc))
		except TypeError:
			pass
	else:
		#This region has a new raw text, so store the raw text for subsequent comparison.
		CJK["previousRawText"] = region.rawText
	CJK["previousCursorPos"] = region.cursorPos


def custom_reportNewText(self,oldString,newString):
	# NVDAHelper can call this on an RPC worker before compositionUpdate has
	# installed the new caret offsets. Only capture Python references here.
	# Field equality, character descriptions and speech belong on the main thread.
	queueHandler.queueFunction(
		queueHandler.eventQueue, _handleImeReportNewText,
		self, oldString, newString, CJK.get("imeBackspaceSerial"),
		CJK.get("imeInputSerial"), _imeRepairGeneration,
	)


def _handleImeReportNewText(self, oldString, newString, backspaceSerial, inputSerial, repairGeneration):
	if repairGeneration != _imeRepairGeneration or not CJK.get("imePluginActive"):
		return
	if inputSerial != CJK.get("imeInputSerial"):
		return
	if _syncImeFocus() is not self:
		# A late callback from a previous field must not refill its buffer or
		# enqueue fresh review speech after focus has moved elsewhere.
		return
	backspaceOwnedUpdate = _noteImeCompositionUpdate(self, oldString, newString, backspaceSerial)
	if backspaceOwnedUpdate:
		# The deletion-review path will speak exactly the character removed by this
		# Backspace. Do not also review the IME's replacement composition text.
		# Example: 今天 -> 金 speaks only "天 天地" here; 金 is reviewed only
		# if a later Backspace actually deletes 金.
		return
	if (config.conf["keyboard"]["speakTypedCharacters"] or config.conf["keyboard"]["speakTypedWords"]):
		newText=calculateInsertedChars(oldString.strip(u'\u3000'),newString.strip(u'\u3000'))
		newSpeechText = None
		newBrailleText = None
		if config.conf["CJKQuickReview"]["speechReview"] == "On" and not isAlphanumeric(newText) and len(newText) == 1:
			try:
				newSpeechText = speechReview_getCharacterDescription(CJK["locale"], newText)
			except TypeError:
				pass
		if (config.conf["CJKQuickReview"]["brailleReview"] == "On" or config.conf["CJKQuickReview"]["brailleReview"] == "Auto") and not isAlphanumeric(newText) and len(newText) == 1:
			try:
				newBrailleText = newText+" "+" ".join(characterProcessing.getCharacterDescription(CJK["locale"], newText))
			except TypeError:
				pass
		if newSpeechText:
			_deliverImeCompositionSpeech(
				self, CJK["imeFocusSerial"], CJK["imeCompositionSerial"], inputSerial,
				repairGeneration, ui.reviewMessage, newSpeechText,
			)
		elif newText:
			_deliverImeCompositionSpeech(
				self, CJK["imeFocusSerial"], CJK["imeCompositionSerial"], inputSerial,
				repairGeneration, speech.speakText, newText,
				symbolLevel=characterProcessing.SymbolLevel.ALL,
			)


def speechReview_getCharacterDescription(locale, character):
	"""
	This function is derived from the default getCharacterDescription function specifically to handle the speechreview mode behavior.
	@param locale: the locale (language[_COUNTRY]) the description should be for.
	@type locale: string
	@param character: the character	 who's description should be retrieved.
	@type character: string
	@return:	the found description for the given character. if speech/Braille review mode is turned on, one description is returned at a time.
	@rtype: string
	"""
	try:
		l=characterProcessing._charDescLocaleDataMap.fetchLocaleData(locale)
	except LookupError:
		if not locale.startswith('en'):
			return characterProcessing.getCharacterDescription('en',character)
		raise LookupError("en")
	desc=l.getCharacterDescription(character)
	if not desc and not locale.startswith('en'):
		desc=characterProcessing.getCharacterDescription('en',character)

	if config.conf["CJKQuickReview"]["speechReview"] == "Off":
	#Perform default behavior.
		return desc
	if not desc:
		#There is no description for the character, so return nothing to allow the character to be passed to the processSymbol function.
		#Allows for speaking of punctuation and symbols absent from the dictionary.
		return None

	#Append the decimal and hexadecimal representation of the character to the description.
	c = ord(character)
	s = "%d," % c+" - ".join(hex(c))
	desc.append(s)
	currentDesc = ""
	if CJK["direction"] != 0 and CJK["previousCharacter"] == character:
		#Determine the list position for the next character description and handle looping between beginning and end of the list.
		CJK["descIndex"] = CJK["descIndex"]+CJK["direction"]
		if abs(CJK["descIndex"]) == len(desc):
			CJK["descIndex"] = 0
	else:
		#The caret or review cursor has moved, so reset the index and store the character for future comparison.
		CJK["previousCharacter"] = character
		CJK["descIndex"] = 0
		if not isAlphanumeric(character):
			#Allow speaking the character alone followed by a pause before the first description.
			#This could be desirable when the user wants to quickly move through a sentence without hearing extra information.
			currentDesc = character

	if currentDesc != "":
		currentDesc = currentDesc+" "+desc[CJK["descIndex"]]
	else:
		currentDesc = desc[CJK["descIndex"]]

	#Free the character descriptions from the decimal and hexadecimal representation at the end of the list.
	#This restores default behavior of the characterProcessing.getCharacterDescription function.
	desc.remove(s)
	return currentDesc


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	def __init__(self):
		global _imeRepairGeneration
		super().__init__()
		_imeRepairGeneration += 1
		CJK["imePluginActive"] = True
		CJK["imeInputSerial"] = 0
		CJK["locale"] = _(getLanguage())	#Stores the locale of NVDA.
		CJK["previousCharacter"] = ""	#Stores the character which had its description spoken last.
		CJK["direction"] =0	#stores the direction in which the list of descriptions is to be enumerated.
		CJK["descIndex"] = 0	#Stores the list position of the previously spoken character description.
		CJK["isReviewCharacter"] = False	#Stores whether the thread resides in either of the modified reviewCurrentCharacter functions.
		CJK["previousRawText"] = None	#Stores the raw text of the Braille region before the last cursor move.
		CJK["previousCursorPos"] = -1	#Stores the position of the cursor before the last cursor move.

		self.default_getSpellingSpeech = speech.getSpellingSpeech
		self.default_handlePendingUpdate = BrailleHandler._handlePendingUpdate
		self.default_reportNewText = InputComposition.reportNewText

		_resetImeSpeechState()
		_syncImeFocus()
		self._imeInputGestureObserver = _recordImeSpeechGesture
		inputCore.decide_executeGesture.register(self._imeInputGestureObserver)
		_installImeSpeechRepair()

		speech.getSpellingSpeech = custom_getSpellingSpeech
		BrailleHandler._handlePendingUpdate = customer_handlePendingUpdate
		InputComposition.reportNewText = custom_reportNewText
		log.info("CJK QuickReview IME caret repair loaded build=1.9.9-caret-position")

	def chooseNVDAObjectOverlayClasses(self, obj, clsList):
		if any(issubclass(cls, ChromiumEditor) for cls in clsList):
			clsList.insert(0, CjkChromiumCaret)

	def event_gainFocus(self, obj, nextHandler):
		_syncImeFocus()
		nextHandler()

	@script(
		gestures=["kb:nvda+0"],
		description=_("Toggle on or off the CJK enhanced UI speech review mode."),
		category=ADDON_SUMMARY,
	)
	def script_ToggleSpeechReview(self,gesture):
		if config.conf["CJKQuickReview"]["speechReview"] == "Off":
			config.conf["CJKQuickReview"]["speechReview"] = "On"
			ui.message(_("Speech review mode %s")%_("On"))
		else:
			config.conf["CJKQuickReview"]["speechReview"] = "Off"
			ui.message(_("Speech review mode %s")%_("Off"))

	@script(
		gestures=["kb:nvda+="],
		description=_("Toggle the Braille review mode between Review, Auto, and Off."),
		category=ADDON_SUMMARY,
	)
	def script_ToggleBrailleReview(self,gesture):
		if config.conf["CJKQuickReview"]["brailleReview"] == "Off":
			config.conf["CJKQuickReview"]["brailleReview"] = "On"
			ui.message(_("Braille review mode %s")%_("On"))
		elif config.conf["CJKQuickReview"]["brailleReview"] == "On":
			config.conf["CJKQuickReview"]["brailleReview"] = "Auto"
			ui.message(_("Braille review mode %s")%_("Auto"))
		else:
			config.conf["CJKQuickReview"]["brailleReview"] = "Off"
			ui.message(_("Braille review mode %s")%_("Off"))

	@script(
		description=_(
			# Translators: Input help mode message for move review cursor to previous character command.
			"Moves the review cursor to the previous character of the current navigator object and speaks it"
		),
		category=ADDON_SUMMARY,
		gestures=("kb:numpad1", "kb(laptop):NVDA+leftArrow", "ts(text):flickLeft")
	)
	def script_review_previousCharacter(self, gesture: inputCore.InputGesture):
		lineInfo=api.getReviewPosition().copy()
		lineInfo.expand(textInfos.UNIT_LINE)
		charInfo=api.getReviewPosition().copy()
		charInfo.expand(textInfos.UNIT_CHARACTER)
		charInfo.collapse()
		res=charInfo.move(textInfos.UNIT_CHARACTER,-1)
		if res==0 or charInfo.compareEndPoints(lineInfo,"startToStart")<0:
			# Translators: a message reported when review cursor is at the leftmost character of the current navigator object's text.
			ui.reviewMessage(_("Left"))
			reviewInfo = api.getReviewPosition().copy()
		else:
			reviewInfo = charInfo
			api.setReviewPosition(reviewInfo)

		# This script is available on the lock screen via getSafeScripts, as such
		# ensure the review position does not contain secure information
		# before announcing this object
		if objectBelowLockScreenAndWindowsIsLocked(reviewInfo.obj):
			ui.reviewMessage(gui.blockAction.Context.WINDOWS_LOCKED.translatedMessage)
			return
		else:
			reviewInfo.expand(textInfos.UNIT_CHARACTER)
			speech.speakTextInfo(
				reviewInfo,
				unit=textInfos.UNIT_CHARACTER,
				reason=controlTypes.OutputReason.CARET
			)

			#Add character description Braille output to the review character when Braille review mode is set to "Auto".
			char = reviewInfo.text.lower()
			if not isAlphanumeric(char) and config.conf["CJKQuickReview"]["brailleReview"] == "Auto":
				try:
					charDesc = characterProcessing.getCharacterDescription(CJK["locale"], char)
					BrailleHandler.message(handler, char+" "+" ".join(charDesc))
				except TypeError:
					pass

	@script(
		gestures=["kb:numPad3", "kb(laptop):nvda+rightarrow"],
		description=_("Moves the review cursor to the next character of the current navigator object and speaks it"),
		category=ADDON_SUMMARY,
	)
	def script_review_nextCharacter(self, gesture: inputCore.InputGesture):
		lineInfo=api.getReviewPosition().copy()
		lineInfo.expand(textInfos.UNIT_LINE)
		charInfo=api.getReviewPosition().copy()
		charInfo.expand(textInfos.UNIT_CHARACTER)
		charInfo.collapse()
		res=charInfo.move(textInfos.UNIT_CHARACTER,1)
		if res==0 or charInfo.compareEndPoints(lineInfo,"endToEnd")>=0:
			# Translators: a message reported when review cursor is at the rightmost character of the current navigator object's text.
			ui.reviewMessage(_("Right"))
			reviewInfo = api.getReviewPosition().copy()
		else:
			reviewInfo = charInfo
			api.setReviewPosition(reviewInfo)

		# This script is available on the lock screen via getSafeScripts, as such
		# ensure the review position does not contain secure information
		# before announcing this object
		if objectBelowLockScreenAndWindowsIsLocked(reviewInfo.obj):
			ui.reviewMessage(gui.blockAction.Context.WINDOWS_LOCKED.translatedMessage)
			return
		else:
			reviewInfo.expand(textInfos.UNIT_CHARACTER)
			speech.speakTextInfo(
				reviewInfo,
				unit=textInfos.UNIT_CHARACTER,
				reason=controlTypes.OutputReason.CARET
			)

			#Add character description Braille output to the review character when Braille review mode is set to "Auto".
			char = reviewInfo.text.lower()
			if not isAlphanumeric(char) and config.conf["CJKQuickReview"]["brailleReview"] == "Auto":
				try:
					charDesc = characterProcessing.getCharacterDescription(CJK["locale"], char)
					BrailleHandler.message(handler, char+" "+" ".join(charDesc))
				except TypeError:
					pass

	@script(
		gestures=["kb:numPad2", "kb(laptop):NVDA+."],
		description=_("Enumerates in forward order through the list of character descriptions in the dictionary."),
		category=ADDON_SUMMARY,
	)
	def script_forward_review_currentCharacter(self,gesture):
		info=api.getReviewPosition().copy()
		# This script is available on the lock screen via getSafeScripts, as such
		# ensure the review position does not contain secure information
		# before announcing this object
		if objectBelowLockScreenAndWindowsIsLocked(info.obj):
			ui.reviewMessage(gui.blockAction.Context.WINDOWS_LOCKED.translatedMessage)
			return

		info.expand(textInfos.UNIT_CHARACTER)
		# Explicitly tether here
		braille.handler.handleReviewMove(shouldAutoTether=True)
		scriptCount=scriptHandler.getLastScriptRepeatCount()

		if config.conf["CJKQuickReview"]["brailleReview"] == "On" or config.conf["CJKQuickReview"]["brailleReview"] == "Auto":
			try:
				char = info.text.lower()
				charDesc = characterProcessing.getCharacterDescription(CJK["locale"], char)
				BrailleHandler.message(handler, char+" "+" ".join(charDesc))
			except TypeError:
				pass

		if config.conf["CJKQuickReview"]["speechReview"] == "On":
			CJK["direction"] = 1
			CJK["isReviewCharacter"] = True
			speech.spellTextInfo(info,useCharacterDescriptions=True)
			CJK["direction"] = 0
			CJK["isReviewCharacter"] = False
		else:
			if scriptCount==0:
				speech.speakTextInfo(info, unit=textInfos.UNIT_CHARACTER, reason=controlTypes.OutputReason.CARET)
			elif scriptCount==1:
				speech.spellTextInfo(info,useCharacterDescriptions=True)
			else:
				try:
					c = ord(info.text)
				except TypeError:
					c = None
				if c is not None:
					speech.speakMessage("%d," % c)
					speech.speakSpelling(hex(c))
					if not(config.conf["CJKQuickReview"]["brailleReview"] == "On" or config.conf["CJKQuickReview"]["brailleReview"] == "Auto"):
						braille.handler.message(f"{c}, {hex(c)}")
				else:
					log.debugWarning("Couldn't calculate ordinal for character %r" % info.text)
					speech.speakTextInfo(info, unit=textInfos.UNIT_CHARACTER, reason=controlTypes.OutputReason.CARET)

	@script(
		gestures=["kb:Shift+numPad2", "kb(laptop):NVDA+Shift+."],
		description=_("Enumerates in reverse order through the list of character descriptions in the dictionary."),
		category=ADDON_SUMMARY,
	)
	def script_reverse_review_currentCharacter(self,gesture):
		info=api.getReviewPosition().copy()
		info.expand(textInfos.UNIT_CHARACTER)
		CJK["direction"] = -1
		CJK["isReviewCharacter"] = True
		speech.spellTextInfo(info,useCharacterDescriptions=True)
		CJK["direction"] = 0
		CJK["isReviewCharacter"] = False

	def terminate(self):
		global _imeRepairGeneration
		CJK["imePluginActive"] = False
		_imeRepairGeneration += 1
		_resetImeSpeechState()
		try:
			inputCore.decide_executeGesture.unregister(self._imeInputGestureObserver)
		except Exception:
			log.debugWarning("Unable to unregister CJK QuickReview IME input observer", exc_info=True)
		_removeImeSpeechRepair()
		if speech.getSpellingSpeech is custom_getSpellingSpeech:
			speech.getSpellingSpeech = self.default_getSpellingSpeech
		if BrailleHandler._handlePendingUpdate is customer_handlePendingUpdate:
			BrailleHandler._handlePendingUpdate = self.default_handlePendingUpdate
		if InputComposition.reportNewText is custom_reportNewText:
			InputComposition.reportNewText = self.default_reportNewText
		super().terminate()
