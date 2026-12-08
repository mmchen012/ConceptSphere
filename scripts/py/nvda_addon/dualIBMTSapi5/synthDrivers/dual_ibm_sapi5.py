# -*- coding: UTF-8 -*-
# Dual IBM TTS / SAPI5 synthesizer driver for NVDA.
# Routes Latin text to IBM TTS and CJK / non-Latin text to SAPI5.

import importlib
import re
import threading
import time
from collections import OrderedDict

try:
	import wx
except Exception:
	wx = None

import synthDriverHandler
from synthDriverHandler import SynthDriver, synthDoneSpeaking, synthIndexReached, VoiceInfo
from logHandler import log
from synthDrivers._dualIbmSapi5Config import read_cjk_config, read_cjk_voice
from synthDrivers._sapi5_32_bridge import Sapi5_32Bridge

try:
	from speech.commands import (
		BreakCommand,
		CharacterModeCommand,
		IndexCommand,
		LangChangeCommand,
		PitchCommand,
		RateCommand,
		VolumeCommand,
	)
except ImportError:
	from speech import (
		BreakCommand,
		CharacterModeCommand,
		IndexCommand,
		LangChangeCommand,
		PitchCommand,
		RateCommand,
		VolumeCommand,
	)

try:
	import addonHandler
	addonHandler.initTranslation()
except Exception:
	_ = lambda s: s


_CJK_RE = re.compile(
	"["
	"\u1100-\u11ff"  # Hangul Jamo
	"\u2e80-\u2eff"  # CJK radicals supplement
	"\u2f00-\u2fdf"  # Kangxi radicals
	"\u3040-\u30ff"  # Hiragana / Katakana
	"\u3100-\u312f"  # Bopomofo
	"\u3130-\u318f"  # Hangul compatibility Jamo
	"\u31a0-\u31bf"  # Bopomofo extended
	"\u31c0-\u31ef"  # CJK strokes
	"\u3400-\u4dbf"  # CJK extension A
	"\u4e00-\u9fff"  # CJK unified ideographs
	"\ua960-\ua97f"  # Hangul Jamo extended A
	"\uac00-\ud7af"  # Hangul syllables
	"\ud7b0-\ud7ff"  # Hangul Jamo extended B
	"\uf900-\ufaff"  # CJK compatibility ideographs
	"\uff00-\uffef"  # Fullwidth forms / halfwidth kana
	"]"
)

_LATIN_RE = re.compile(
	"["
	"A-Za-z"
	"\u00c0-\u024f"  # Latin-1 supplement, extended-A/B
	"\u1e00-\u1eff"  # Latin extended additional
	"]"
)


class _Segment(object):
	def __init__(self, backendName, sequence):
		self.backendName = backendName
		self.sequence = sequence


class SynthDriver(synthDriverHandler.SynthDriver):
	name = "dual_ibm_sapi5"
	description = "Dual IBM TTS / 32-bit SAPI5"
	supportedCommands = {
		IndexCommand,
		CharacterModeCommand,
		LangChangeCommand,
		BreakCommand,
		PitchCommand,
		RateCommand,
		VolumeCommand,
	}
	supportedNotifications = {synthIndexReached, synthDoneSpeaking}
	# Keep the settings surface minimal for NVDA 2024.x compatibility.
	# The CJK voice is configured by a Tools menu dialog instead of NVDA's
	# Speech settings panel, because custom synth settings caused Settings
	# dialog failures on some NVDA 2024.4.x installations.
	supportedSettings = (
		SynthDriver.RateSetting(),
		SynthDriver.PitchSetting(),
		SynthDriver.VolumeSetting(),
	)

	@classmethod
	def check(cls):
		# Do not call ibmeci.SynthDriver.check() here.
		# The IBM TTS driver returns False until the user has configured the
		# IBM/Eloquence library path, and NVDA hides any synth whose check()
		# returns False.  For this wrapper, being visible in the synth list is
		# useful so the user can select it after configuring IBM TTS.  The real
		# backend initialization still happens in __init__ and will report a
		# clear Synthesizer Error if IBM TTS is not configured correctly.
		try:
			importlib.import_module("synthDrivers.ibmeci")
		except Exception:
			log.debugWarning("Dual IBM/SAPI5: IBM TTS backend import failed", exc_info=True)
			return False
		# NVDA 2026 provides a native proxy that hosts the normal SAPI5 driver in
		# its 32-bit synth process. Prefer that path because it preserves NVDA's
		# own speech lifecycle, cancellation and completion notifications. Keep
		# the PowerShell bridge only as a compatibility fallback.
		return cls._loadSapiClass("sapi5_32") is not None or Sapi5_32Bridge.check()

	@classmethod
	def _loadSapiClass(cls, driverName):
		try:
			module = importlib.import_module("synthDrivers.%s" % driverName)
			driverClass = getattr(module, "SynthDriver")
			if hasattr(driverClass, "check") and not driverClass.check():
				return None
			return driverClass
		except Exception:
			return None

	def __init__(self):
		self._queue = []
		self._queueLock = threading.RLock()
		self._activeBackendName = None
		self._activeBackendSynth = None
		self._speechGeneration = 0
		# Short backend-specific drain delays.  Version 0.2.5 used a long
		# text-length estimate to avoid overlap, but that created long pauses.
		# Keep routing identical to 0.2.5 and only shorten the handoff wait.
		self._handoffDelayMs = 5
		self._latinToNonLatinDelayMs = 90
		self._postCjkDelayMs = 90
		# Author IDs such as "by michael_chen" are Latin, while the display
		# name that follows is often CJK.  That boundary needs a little more
		# acoustic separation than ordinary mixed text so the two names do not
		# fuse into one jumbled utterance.
		self._authorLatinToCjkDelayMs = 260
		# Even same-backend speech gets a tiny tail gap. This is deliberately much
		# shorter than a Latin/CJK handoff, but prevents adjacent IBM utterances from
		# sharing the final audio buffer on some devices.
		self._sameBackendDelayMs = 0
		# Explicit punctuation pauses requested for both IBM and CJK speech.
		# These are injected as NVDA BreakCommand objects before script routing,
		# so the pause follows the punctuation regardless of which backend owns it.
		self._punctuationPauseMs = {
			u",": 1105,
			u"，": 1105,
			u":": 120,
			u"：": 120,
			u".": 130,
			u"。": 130,
		}
		# NVDA normally calls synth.cancel() immediately before replacement speech.
		# Both IBM ECI and the 32-bit SAPI proxy cancel asynchronously, so clearing
		# ownership at cancel() time lets the replacement start while the previous
		# backend is still draining. A cancel barrier keeps one audio owner until
		# the purge has had time to reach the backend.
		self._cancelBarrierLatinMs = 220
		self._cancelBarrierNonLatinMs = 180
		self._cancelBarrierSynth = None
		self._cancelBarrierBackendName = None
		self._cancelBarrierToken = 0
		self._cancelBarrierTimer = None
		self._cancelBarrierDoneSeen = False
		self._cancelBarrierReleasePending = False
		# When a heading-navigation replacement is already waiting and the
		# cancelled backend positively reports done, do not force the full
		# fallback barrier to elapse. Keep only a short post-cancel drain window.
		self._headingCancelDoneDrainLatinMs = 45
		self._headingCancelDoneDrainNonLatinMs = 70
		self._currentSpeechIsHeading = False
		# Latin-only NVDA speech (typed characters, ordinary controls, window text)
		# must stay responsive. It bypasses the mixed-speech cancel barrier and
		# restarts IBM immediately. IBM normally emits one late done notification
		# for the cancelled utterance, so suppress only that first very-early done
		# after an immediate Latin restart. Mixed Latin/CJK speech keeps the stricter
		# ownership barrier below.
		self._currentSpeechFastLatin = False
		self._latinFastIgnoreDoneUntil = 0.0
		# Guard against stale backend done-speaking notifications.
		# During fast heading navigation, a cancelled backend can report done just
		# after a new segment has started on the same backend object.  Without a
		# minimum-done window, that stale notification can advance the queue and
		# start the other backend while the current segment is still speaking.
		self._activeSegmentStartedAt = 0.0
		self._activeSegmentMinDoneAt = 0.0
		self._activeSegmentText = u""
		# Every routed segment carries a private IndexCommand completion marker.
		# Unlike synthDoneSpeaking, the marker identifies the exact segment that
		# reached the end, so a stale done event from a cancelled SAPI/IBM utterance
		# cannot advance the current queue.
		self._activeCompletionIndex = None
		# A private index identifies the exact routed segment, but reaching an
		# index is not sufficient proof that audible output has drained. Require
		# the exact private index first and then that backend's synthDoneSpeaking
		# notification before advancing to another backend.
		self._activeCompletionIndexReached = False
		self._activeDoneSeen = False
		self._internalIndexCounter = 60000
		self._reservedUserIndexes = set()
		# Kept for cancellation compatibility with 0.4.4; private completion
		# indexes supersede the deferred done-speaking heuristic.
		# A backend can report done immediately after a new segment starts.  With
		# NVDA's 32-bit SAPI proxy this is often the only completion notification
		# we receive for that segment.  Keep one guarded pending completion so it
		# can be replayed after the stale-notification window instead of being lost.
		self._deferredDoneTimer = None
		self._nextSegmentTimer = None
		self._isTerminating = False
		self._nonLatinDriver = "sapi5_32"
		self._rate = 50
		self._pitch = 50
		self._volume = 100
		self._registerNotifications()
		self._initBackends()

	def _registerNotifications(self):
		for notification, handler in (
			(synthDoneSpeaking, self._onBackendDoneSpeaking),
			(synthIndexReached, self._onBackendIndexReached),
		):
			try:
				notification.register(handler)
			except Exception:
				log.debugWarning("Dual IBM/SAPI5: could not register notification hook", exc_info=True)

	def _unregisterNotifications(self):
		for notification, handler in (
			(synthDoneSpeaking, self._onBackendDoneSpeaking),
			(synthIndexReached, self._onBackendIndexReached),
		):
			try:
				notification.unregister(handler)
			except Exception:
				pass

	def _initBackends(self):
		ibmModule = importlib.import_module("synthDrivers.ibmeci")
		try:
			self._latinSynth = ibmModule.SynthDriver()
		except Exception:
			log.error(
				"Dual IBM/SAPI5: IBM TTS backend failed to initialize. "
				"Configure the IBM TTS library path in NVDA Settings > IBMTTS, "
				"then restart NVDA.",
				exc_info=True,
			)
			raise
		self._nonLatinSynth = self._createNonLatinSynth(self._nonLatinDriver)
		self._applyCommonSettings()

	def _createNonLatinSynth(self, requestedName):
		# First use NVDA's own 32-bit synth-driver proxy.  Unlike the PowerShell
		# bridge, this path is integrated with NVDA's normal synth host and emits
		# completion/cancellation notifications using the same protocol as the
		# built-in SAPI5 driver.
		driverClass = self._loadSapiClass("sapi5_32")
		if driverClass is not None:
			try:
				synth = driverClass()
				self._nonLatinDriver = "sapi5_32"
				self._applyConfiguredNonLatinVoice(synth)
				log.info("Dual IBM/SAPI5: using NVDA native 32-bit SAPI5 proxy for CJK")
				return synth
			except Exception:
				log.warning("Dual IBM/SAPI5: NVDA native 32-bit SAPI5 proxy failed; trying compatibility bridge", exc_info=True)

		try:
			synth = Sapi5_32Bridge()
			self._nonLatinDriver = "sapi5_32_bridge"
			self._applyConfiguredNonLatinVoice(synth)
			log.info("Dual IBM/SAPI5: using message-pumped 32-bit SAPI5 compatibility bridge for CJK")
			return synth
		except Exception:
			log.error("Dual IBM/SAPI5: could not initialize any 32-bit SAPI5 CJK backend", exc_info=True)
			raise

	def _applyConfiguredNonLatinVoice(self, synth):
		settings = read_cjk_config()
		voiceId = settings.get("voice") or ""
		if voiceId:
			try:
				availableVoices = getattr(synth, "availableVoices", None)
				if availableVoices is not None and voiceId not in availableVoices:
					log.warning("Dual IBM/SAPI5: configured CJK voice is not in SAPI5 availableVoices: %s" % voiceId)
				setattr(synth, "voice", voiceId)
				log.info("Dual IBM/SAPI5: configured CJK SAPI5 voice applied")
			except Exception:
				log.error("Dual IBM/SAPI5: failed to apply configured CJK SAPI5 voice", exc_info=True)
		else:
			log.info("Dual IBM/SAPI5: no configured CJK SAPI5 voice; using SAPI5 default voice")
		self._applyConfiguredNonLatinSettings(synth, settings)

	def _applyConfiguredNonLatinSettings(self, synth=None, settings=None):
		if synth is None:
			synth = getattr(self, "_nonLatinSynth", None)
		if synth is None:
			return
		if settings is None:
			settings = read_cjk_config()
		for propName in ("rate", "pitch", "volume"):
			try:
				setattr(synth, propName, int(settings.get(propName)))
			except Exception:
				log.debugWarning("Dual IBM/SAPI5: could not apply configured CJK %s" % propName, exc_info=True)

	def _applyCommonSettings(self):
		# Main NVDA Speech settings continue to control the IBM/Latin backend.
		# The CJK backend uses its own Tools-menu settings so changing IBM rate,
		# pitch, or volume does not silently overwrite the saved CJK voice tuning.
		latinBackend = getattr(self, "_latinSynth", None)
		for propName, value in (("rate", self._rate), ("pitch", self._pitch), ("volume", self._volume)):
			if latinBackend is None:
				continue
			try:
				setattr(latinBackend, propName, value)
			except Exception:
				pass
		self._applyConfiguredNonLatinSettings()

	def _get_rate(self):
		return self._rate

	def _set_rate(self, value):
		self._rate = int(value)
		self._applyCommonSettings()

	def _get_pitch(self):
		return self._pitch

	def _set_pitch(self, value):
		self._pitch = int(value)
		self._applyCommonSettings()

	def _get_volume(self):
		return self._volume

	def _set_volume(self, value):
		self._volume = int(value)
		self._applyCommonSettings()

	def _get_language(self):
		try:
			return self._latinSynth.language
		except Exception:
			return "en"

	def _set_language(self, value):
		for backend in (getattr(self, "_latinSynth", None), getattr(self, "_nonLatinSynth", None)):
			try:
				backend.language = value
			except Exception:
				pass

	def _get_lastIndex(self):
		for backend in (getattr(self, "_latinSynth", None), getattr(self, "_nonLatinSynth", None)):
			try:
				return backend.lastIndex
			except Exception:
				pass
		return None

	def speak(self, speechSequence):
		# Materialize once so we can normalize structural speech and punctuation
		# before deciding whether this utterance needs dual-backend routing.
		speechSequence = list(speechSequence)
		isHeading = self._isHeadingSpeechSequence(speechSequence)
		speechSequence = self._normalizeHeadingSequence(speechSequence)
		speechSequence = self._injectPunctuationPauses(speechSequence)
		segments = self._buildSegments(speechSequence)
		fastLatin = bool(segments) and all(segment.backendName == "latin" for segment in segments)
		reservedIndexes = set()
		for item in speechSequence:
			if isinstance(item, IndexCommand):
				try:
					reservedIndexes.add(int(item.index))
				except Exception:
					pass
		self._cancelNextSegmentTimer()
		# Latin-only speech is the common interactive path: typed characters,
		# control labels and most ordinary UI speech. Do not impose the 220 ms
		# mixed-speech cancellation barrier on it. If IBM is already the owner,
		# cancel it immediately and start the replacement immediately, matching the
		# responsiveness of the native IBM synthesizer. A short stale-done filter in
		# _onBackendDoneSpeaking protects the replacement from the cancelled
		# utterance's trailing done notification.
		with self._queueLock:
			previousActiveSynth = self._activeBackendSynth
			previousActiveName = self._activeBackendName
			previousWasFastLatin = self._currentSpeechFastLatin
			barrierActive = self._cancelBarrierSynth is not None
			self._speechGeneration += 1
			generation = self._speechGeneration
			self._queue = segments
			self._reservedUserIndexes = reservedIndexes
			self._currentSpeechFastLatin = fastLatin
			self._currentSpeechIsHeading = isHeading
			self._activeBackendName = None
			self._activeBackendSynth = None
			self._activeCompletionIndex = None
			self._activeCompletionIndexReached = False
			self._activeDoneSeen = False
			self._activeEarliestNextTime = 0.0
			self._activeSegmentStartedAt = 0.0
			self._activeSegmentMinDoneAt = 0.0
			self._activeSegmentText = u""

		if fastLatin and previousActiveSynth is getattr(self, "_latinSynth", None):
			try:
				previousActiveSynth.cancel()
			except Exception:
				log.debugWarning("Dual IBM/SAPI5: immediate Latin replacement cancel failed", exc_info=True)
			with self._queueLock:
				self._latinFastIgnoreDoneUntil = time.time() + 0.25
			log.debug("Dual IBM/SAPI5: fast Latin replacement; skipped mixed-speech cancel barrier")
			self._speakNextSegment(generation)
			return

		if previousActiveSynth is not None:
			self._armCancelBarrier(previousActiveSynth, previousActiveName, reason="replacement speak")
			return
		if barrierActive or self._isCancelBarrierActive():
			if isHeading:
				self._requestHeadingBarrierReleaseIfDone()
			log.debug("Dual IBM/SAPI5: replacement speech queued behind active cancel barrier")
			return
		self._speakNextSegment(generation)

	def _isHeadingSpeechSequence(self, speechSequence):
		for item in speechSequence:
			if not isinstance(item, str):
				continue
			text = item.strip()
			if re.match(r"^heading$", text, re.IGNORECASE):
				return True
			if re.match(r"^heading\s+(?:level\s+)?[1-9]$", text, re.IGNORECASE):
				return True
		return False

	def _normalizeHeadingSequence(self, speechSequence):
		"""Speak heading role/level and heading content before surrounding context.

		NVDA commonly emits browse-mode headings as::

			["content", "heading", "level 4"]

		Backward navigation can also prepend context such as::

			["Message List", "grouping", "content", "heading", "level 4"]

		The old normalizer inserted the prefix before the *first* text item, which
		made Shift+4 spend its first second speaking surrounding context before it
		reached the heading itself.  Identify the actual heading content as the
		nearest text item to the heading marker and move the pair to the front as
		"heading level 4 <content>".  Other context is preserved afterward.
		"""
		sequence = list(speechSequence)
		headingIndexes = []
		levelIndexes = []
		headingLevel = None
		for index, item in enumerate(sequence):
			if not isinstance(item, str):
				continue
			text = item.strip()
			if re.match(r"^heading$", text, re.IGNORECASE):
				headingIndexes.append(index)
				continue
			match = re.match(r"^level\s+([1-9])$", text, re.IGNORECASE)
			if match:
				levelIndexes.append(index)
				headingLevel = match.group(1)
				continue
			match = re.match(r"^heading\s+(?:level\s+)?([1-9])$", text, re.IGNORECASE)
			if match:
				headingIndexes.append(index)
				headingLevel = match.group(1)
		if not headingIndexes:
			return sequence

		removedStructural = set(headingIndexes + levelIndexes)
		anchor = min(headingIndexes)
		contentIndex = None
		# In NVDA's usual form the heading content is the nearest text before the
		# heading role.  This also skips earlier context such as "grouping".
		for index in range(anchor - 1, -1, -1):
			item = sequence[index]
			if index in removedStructural or not isinstance(item, str) or not item.strip():
				continue
			contentIndex = index
			break
		# Some NVDA paths put role/level before the content.
		if contentIndex is None:
			for index in range(max(removedStructural) + 1, len(sequence)):
				item = sequence[index]
				if isinstance(item, str) and item.strip():
					contentIndex = index
					break

		prefix = u"heading"
		if headingLevel:
			prefix += u" level " + headingLevel
		prefix += u" "

		# Preserve command objects that precede all text (normally LangChangeCommand)
		# so language/state setup still applies to the normalized utterance.
		leadingCommandIndexes = []
		for index, item in enumerate(sequence):
			if isinstance(item, str):
				break
			leadingCommandIndexes.append(index)

		result = [sequence[index] for index in leadingCommandIndexes]
		result.append(prefix)
		if contentIndex is not None:
			result.append(sequence[contentIndex])

		skipped = set(removedStructural)
		skipped.update(leadingCommandIndexes)
		if contentIndex is not None:
			skipped.add(contentIndex)
		for index, item in enumerate(sequence):
			if index in skipped:
				continue
			result.append(item)
		log.debug(
			"Dual IBM/SAPI5: normalized heading to %r + content before surrounding context"
			% prefix.strip()
		)
		return result

	def _injectPunctuationPauses(self, speechSequence):
		"""Insert configured BreakCommand pauses immediately after punctuation."""
		result = []
		insertedCount = 0
		for item in speechSequence:
			if not isinstance(item, str) or not item:
				result.append(item)
				continue
			start = 0
			for index, ch in enumerate(item):
				pauseMs = self._punctuationPauseMs.get(ch)
				if pauseMs is None:
					continue
				# Keep the punctuation itself attached to the spoken text, then place
				# the break directly after it.
				piece = item[start:index + 1]
				if piece:
					result.append(piece)
				result.append(BreakCommand(int(pauseMs)))
				insertedCount += 1
				start = index + 1
			if start < len(item):
				result.append(item[start:])
			elif start == 0:
				result.append(item)
		if insertedCount:
			log.debug(
				"Dual IBM/SAPI5: inserted %d configured punctuation pause(s)" % insertedCount
			)
		return result

	def _buildSegments(self, speechSequence):
		segments = []
		currentBackend = None
		currentSequence = []
		pendingCommands = []
		for item in speechSequence:
			if isinstance(item, str):
				for backendName, text in self._splitText(item):
					if not text:
						continue
					if currentBackend != backendName:
						if currentSequence:
							segments.append(_Segment(currentBackend, currentSequence))
						currentBackend = backendName
						currentSequence = list(pendingCommands)
						pendingCommands = []
					currentSequence.append(text)
			else:
				if currentSequence:
					currentSequence.append(item)
				else:
					pendingCommands.append(item)
		if currentSequence:
			segments.append(_Segment(currentBackend, currentSequence))
		elif pendingCommands:
			segments.append(_Segment("latin", pendingCommands))
		return segments

	def _splitText(self, text):
		# Split a raw text buffer before it is sent to either backend.  Neutral
		# characters, such as spaces and punctuation, are attached to the nearest
		# surrounding script run so punctuation does not become a separate backend
		# switch.  Example: "Hello 你好 world" becomes:
		# latin: "Hello " / nonLatin: "你好 " / latin: "world".
		parts = []
		currentKind = None
		buffer = []
		for index, ch in enumerate(text):
			kind = self._classifyChar(ch)
			if kind == "neutral":
				kind = currentKind or self._nextStrongKind(text, index + 1) or "latin"
			if currentKind is None:
				currentKind = kind
			if kind != currentKind:
				if buffer:
					parts.append((currentKind, "".join(buffer)))
				buffer = [ch]
				currentKind = kind
			else:
				buffer.append(ch)
		if buffer:
			parts.append((currentKind or "latin", "".join(buffer)))
		return self._smoothEmbeddedNumberParts(parts)

	def _smoothEmbeddedNumberParts(self, parts):
		# Keep the selected number synthesizer authoritative.  A previous build used
		# embedded-number smoothing to keep short numeric islands inside CJK chunks,
		# but that made numbers speak with SAPI5 even when the user selected
		# "Latin / IBM TTS".  Therefore, when numbers are set to Latin, do not retag
		# numeric chunks as nonLatin.
		try:
			if self._getNumberSynthKind() == "latin":
				return parts
			if self._getEmbeddedNumberMode() != "cjk":
				return parts
		except Exception:
			return parts
		if len(parts) < 3:
			return parts
		updated = []
		for index, (kind, text) in enumerate(parts):
			if kind == "latin" and self._isNumberLikeLatinText(text):
				previousKind = parts[index - 1][0] if index > 0 else None
				nextKind = parts[index + 1][0] if index + 1 < len(parts) else None
				if previousKind == "nonLatin" and nextKind == "nonLatin":
					kind = "nonLatin"
			updated.append((kind, text))
		# Merge adjacent pieces after retagging numeric islands.
		merged = []
		for kind, text in updated:
			if merged and merged[-1][0] == kind:
				merged[-1] = (kind, merged[-1][1] + text)
			else:
				merged.append((kind, text))
		return merged

	def _getNumberSynthKind(self):
		try:
			value = str(read_cjk_config().get("numberSynth", "latin")).lower()
		except Exception:
			value = "latin"
		return "nonLatin" if value in ("cjk", "nonlatin") else "latin"

	def _nextStrongKind(self, text, startIndex):
		for ch in text[startIndex:]:
			kind = self._classifyChar(ch)
			if kind != "neutral":
				return kind
		return None

	def _classifyChar(self, ch):
		if _CJK_RE.match(ch):
			return "nonLatin"
		if _LATIN_RE.match(ch):
			return "latin"
		if ch.isdigit():
			return self._getNumberSynthKind()
		if ch.isspace() or ch in '. ,;:!?()[]{}<>/\\|\'"-_=+*&^%$#@~`，。；：！？（）【】《》、'.replace(" ", ""):
			return "neutral"
		if ord(ch) > 127:
			return "nonLatin"
		return "latin"

	def _backendForName(self, backendName):
		if backendName == "nonLatin":
			return self._nonLatinSynth
		return self._latinSynth

	def _nextInternalCompletionIndex(self):
		# IBM ECI indexes are safest inside the unsigned 16-bit range.  Keep a
		# rotating private window below IBM's own 0xffff end marker and avoid any
		# IndexCommand values already supplied by NVDA for this utterance.
		with self._queueLock:
			for _ in range(5001):
				value = int(self._internalIndexCounter)
				self._internalIndexCounter += 1
				if self._internalIndexCounter > 65000:
					self._internalIndexCounter = 60000
				if value not in self._reservedUserIndexes:
					return value
		# This is practically unreachable, but never collide with a user index.
		raise RuntimeError("Dual IBM/SAPI5: no private completion index available")

	def _speakNextSegment(self, generation=None):
		with self._queueLock:
			if generation is None:
				generation = self._speechGeneration
			if self._isTerminating or generation != self._speechGeneration:
				return
			if not self._queue:
				self._activeBackendName = None
				self._activeBackendSynth = None
				synthDoneSpeaking.notify(synth=self)
				return
			segment = self._queue.pop(0)
			self._activeBackendName = segment.backendName
		backend = self._backendForName(segment.backendName)
		with self._queueLock:
			if generation != self._speechGeneration:
				return
			self._activeBackendSynth = backend
		try:
			# Speak only one pre-split segment at a time.  Backend done-speaking
			# notifications serialize the queue.  A short per-segment guard below
			# prevents stale done notifications from a cancelled previous utterance
			# from advancing the queue too early.
			segmentText = self._segmentTextForTiming(segment.sequence)
			now = time.time()
			completionIndex = self._nextInternalCompletionIndex()
			with self._queueLock:
				if generation != self._speechGeneration:
					return
				self._activeSegmentStartedAt = now
				self._activeSegmentText = segmentText
				self._activeSegmentMinDoneAt = now + (self._minimumDoneGuardMs(segment.backendName, segmentText) / 1000.0)
				self._activeCompletionIndex = completionIndex
				self._activeCompletionIndexReached = False
				self._activeDoneSeen = False
			sequenceWithCompletion = list(segment.sequence)
			sequenceWithCompletion.append(IndexCommand(completionIndex))
			log.debug(
				"Dual IBM/SAPI5: speaking %s segment with completion index=%d textChars=%d"
				% (segment.backendName, completionIndex, len(segmentText))
			)
			backend.speak(sequenceWithCompletion)
		except Exception:
			log.error("Dual IBM/SAPI5: backend %s failed while speaking" % segment.backendName, exc_info=True)
			self._scheduleNextSegment(generation, 0)

	def _segmentTextForTiming(self, sequence):
		try:
			return "".join(item for item in sequence if isinstance(item, str))
		except Exception:
			return ""

	def _isNumberLikeLatinText(self, text):
		text = text or ""
		hasDigit = False
		for ch in text:
			if ch.isdigit():
				hasDigit = True
				continue
			# Allow common number punctuation, separators, spaces, currency, and signs.
			if ch.isspace() or ch in u".,:/\\-+()[]{}%$€£¥＄￥，。．、：／－＋（）［］｛｝％":
				continue
			return False
		return hasDigit

	def _getEmbeddedNumberMode(self):
		try:
			value = str(read_cjk_config().get("embeddedNumberMode", "cjk")).lower()
		except Exception:
			value = "cjk"
		return "strict" if value in ("strict", "number", "latin") else "cjk"

	def _estimateSegmentSeconds(self, backendName, text):
		text = text or ""
		cjkCount = len([ch for ch in text if self._classifyChar(ch) == "nonLatin"])
		latinCount = len([ch for ch in text if self._classifyChar(ch) == "latin"])
		neutralCount = max(0, len(text) - cjkCount - latinCount)
		try:
			rate = int(read_cjk_config().get("rate", 50)) if backendName == "nonLatin" else int(self._rate)
		except Exception:
			rate = 50
		rateFactor = 1.0 + ((rate - 50) / 120.0)
		if rateFactor < 0.55:
			rateFactor = 0.55
		if backendName == "nonLatin":
			seconds = 0.25 + (cjkCount / (4.8 * rateFactor)) + ((latinCount + neutralCount) / (11.0 * rateFactor))
		else:
			seconds = 0.25 + ((latinCount + neutralCount) / (13.0 * rateFactor)) + (cjkCount / (4.5 * rateFactor))
		minimum = float(self._minSegmentMs) / 1000.0
		if seconds < minimum:
			seconds = minimum
		if seconds > 8.0:
			seconds = 8.0
		return seconds

	def _minimumDoneGuardMs(self, backendName, text):
		text = text or ""
		strongChars = 0
		for ch in text:
			if self._classifyChar(ch) != "neutral":
				strongChars += 1
		if strongChars <= 0:
			return 0
		# The native 32-bit SAPI proxy can report both the bookmark and
		# synthDoneSpeaking almost immediately after submission, while audible CJK
		# is still playing. Treat those notifications as protocol completion, not
		# audio completion, and enforce a conservative minimum audible window.
		if backendName == "nonLatin":
			guard = 180 + (strongChars * 35)
			if guard < 220:
				guard = 220
			if guard > 1200:
				guard = 1200
			return guard
		# IBM's done notification is already delayed until WavePlayer.idle(), but a
		# modest floor also protects against stale completion after cancellation.
		guard = 120 + (strongChars * 8)
		if guard < 160:
			guard = 160
		if guard > 700:
			guard = 700
		return guard

	def _scheduleNextSegment(self, generation, delayMs=None):
		# Do not use wx.CallLater here.  wx.CallLater creates a wx.Timer for
		# every scheduled handoff, and on some NVDA/wx builds frequent mixed
		# IBM/SAPI switching can produce repeated:
		#   Couldn't create a timer (error 0: The operation completed successfully.)
		# Use at most one Python timer, then marshal back to the wx/main thread with
		# wx.CallAfter when available.  This keeps the speech path compatible with
		# NVDA without allocating a new wx.Timer for each segment.
		if delayMs is None:
			delayMs = self._handoffDelayMs
		try:
			delayMs = int(delayMs)
		except Exception:
			delayMs = self._handoffDelayMs
		delaySeconds = float(max(0, delayMs)) / 1000.0

		def runNextOnMainThread():
			with self._queueLock:
				if generation != self._speechGeneration or self._isTerminating:
					return
			self._speakNextSegment(generation)

		def timerCallback():
			with self._queueLock:
				if generation != self._speechGeneration or self._isTerminating:
					return
				self._nextSegmentTimer = None
			try:
				if wx is not None:
					wx.CallAfter(runNextOnMainThread)
					return
			except Exception:
				log.debugWarning("Dual IBM/SAPI5: wx.CallAfter failed; running next segment directly", exc_info=True)
			runNextOnMainThread()

		with self._queueLock:
			oldTimer = getattr(self, "_nextSegmentTimer", None)
			if oldTimer is not None:
				try:
					oldTimer.cancel()
				except Exception:
					pass
			timer = threading.Timer(delaySeconds, timerCallback)
			timer.daemon = True
			self._nextSegmentTimer = timer
		timer.start()

	def _completeActiveSegment(self, synth, completionIndex=None):
		with self._queueLock:
			if synth is not self._activeBackendSynth:
				return False
			if completionIndex is not None and completionIndex != self._activeCompletionIndex:
				return False
			generation = self._speechGeneration
			finishedBackendName = self._activeBackendName
			finishedSegmentText = self._activeSegmentText
			nextBackendName = self._queue[0].backendName if self._queue else None
			nextSegmentText = self._segmentTextForTiming(self._queue[0].sequence) if self._queue else u""
			if nextBackendName is None:
				self._currentSpeechFastLatin = False
			deferredTimer = getattr(self, "_deferredDoneTimer", None)
			self._deferredDoneTimer = None
			self._activeBackendSynth = None
			self._activeBackendName = None
			self._activeCompletionIndex = None
			self._activeCompletionIndexReached = False
			self._activeDoneSeen = False
			self._activeSegmentStartedAt = 0.0
			self._activeSegmentMinDoneAt = 0.0
			self._activeSegmentText = u""
		if deferredTimer is not None:
			try:
				deferredTimer.cancel()
			except Exception:
				pass
		delayMs = self._delayAfterBackendSwitch(
			finishedBackendName, nextBackendName, finishedSegmentText, nextSegmentText
		)
		log.debug(
			"Dual IBM/SAPI5: completed %s segment; next=%s handoffDelayMs=%d"
			% (finishedBackendName, nextBackendName, delayMs)
		)
		self._scheduleNextSegment(generation, delayMs)
		return True

	def _maybeCompleteActiveAfterSignals(self, synth, completionIndex):
		with self._queueLock:
			if synth is not self._activeBackendSynth:
				return
			if completionIndex != self._activeCompletionIndex:
				return
			if not self._activeCompletionIndexReached or not self._activeDoneSeen:
				return
			generation = self._speechGeneration
			minDoneAt = self._activeSegmentMinDoneAt
			backendName = self._activeBackendName
		now = time.time()
		if minDoneAt and now < minDoneAt:
			remainingMs = max(1, int((minDoneAt - now) * 1000.0))
			log.debug(
				"Dual IBM/SAPI5: both completion signals arrived early for %s index=%d; "
				"deferring audible completion %d ms"
				% (backendName, completionIndex, remainingMs)
			)

			def replayAfterGuard():
				with self._queueLock:
					self._deferredDoneTimer = None
					if generation != self._speechGeneration or self._isTerminating:
						return
					if synth is not self._activeBackendSynth:
						return
					if completionIndex != self._activeCompletionIndex:
						return
					if not self._activeCompletionIndexReached or not self._activeDoneSeen:
						return
					activeName = self._activeBackendName
				log.debug(
					"Dual IBM/SAPI5: audible-time guard elapsed for %s index=%d; advancing routed queue"
					% (activeName, completionIndex)
				)
				self._completeActiveSegment(synth, completionIndex)

			with self._queueLock:
				oldTimer = self._deferredDoneTimer
				if oldTimer is not None:
					try:
						oldTimer.cancel()
					except Exception:
						pass
				timer = threading.Timer(float(remainingMs) / 1000.0, replayAfterGuard)
				timer.daemon = True
				self._deferredDoneTimer = timer
			timer.start()
			return
		self._completeActiveSegment(synth, completionIndex)

	def _onBackendDoneSpeaking(self, synth):
		if synth is self:
			return
		# Immediate IBM cancellation for Latin-only interactive speech can produce
		# one trailing done notification from the cancelled utterance. If a newer
		# fast-Latin utterance has already started, consume only that first very
		# early done instead of letting it complete the newer utterance.
		if synth is getattr(self, "_latinSynth", None):
			with self._queueLock:
				ignoreUntil = self._latinFastIgnoreDoneUntil
				isFastLatin = self._currentSpeechFastLatin
				hasActiveLatin = synth is self._activeBackendSynth
			if isFastLatin and hasActiveLatin and ignoreUntil and time.time() < ignoreUntil:
				with self._queueLock:
					self._latinFastIgnoreDoneUntil = 0.0
				log.debug("Dual IBM/SAPI5: ignored stale IBM done after immediate Latin replacement")
				return
		with self._queueLock:
			barrierSynth = self._cancelBarrierSynth
			barrierName = self._cancelBarrierBackendName
		if synth is barrierSynth:
			with self._queueLock:
				self._cancelBarrierDoneSeen = True
			log.debug("Dual IBM/SAPI5: %s done observed inside cancel barrier" % barrierName)
			self._requestHeadingBarrierReleaseIfDone()
			return
		with self._queueLock:
			if synth is not self._activeBackendSynth:
				return
			completionIndex = self._activeCompletionIndex
			backendName = self._activeBackendName
			if completionIndex is not None:
				self._activeDoneSeen = True
				indexReached = self._activeCompletionIndexReached
			else:
				indexReached = False
		if completionIndex is not None:
			if not indexReached:
				log.debug(
					"Dual IBM/SAPI5: %s done arrived before private completion index=%d; remembering it"
					% (backendName, completionIndex)
				)
				return
			log.debug(
				"Dual IBM/SAPI5: %s done + private completion index=%d received; checking audible-time guard"
				% (backendName, completionIndex)
			)
			self._maybeCompleteActiveAfterSignals(synth, completionIndex)
			return
		self._completeActiveSegment(synth)

	def _delayAfterBackendSwitch(self, finishedBackendName, nextBackendName, finishedText=u"", nextText=u""):
		if not nextBackendName:
			return 0
		# Keep Latin author IDs and the following CJK display name perceptually
		# separate.  A normal 90 ms handoff is enough for ordinary mixed prose,
		# but names such as "by michael_chen 陳暐民" otherwise run together.
		if finishedBackendName == "latin" and nextBackendName == "nonLatin":
			if re.search(r"\bby\s+[A-Za-z0-9_.-]+\s*$", finishedText or u"", re.IGNORECASE):
				log.debug("Dual IBM/SAPI5: using author-name Latin->CJK drain gap %d ms" % self._authorLatinToCjkDelayMs)
				return self._authorLatinToCjkDelayMs
		# Give the 32-bit CJK engine a small audio-drain gap after it reports
		# completion.  Apply this before considering the next backend so every
		# following chunk starts 90 ms after the end of CJK speech.
		if finishedBackendName == "nonLatin":
			return self._postCjkDelayMs
		if finishedBackendName == nextBackendName:
			return self._sameBackendDelayMs
		if finishedBackendName == "latin" and nextBackendName == "nonLatin":
			return self._latinToNonLatinDelayMs
		return self._handoffDelayMs

	def _onBackendIndexReached(self, synth, index):
		if synth not in (getattr(self, "_latinSynth", None), getattr(self, "_nonLatinSynth", None)):
			return
		try:
			indexValue = int(index)
		except Exception:
			indexValue = index
		with self._queueLock:
			activeSynth = self._activeBackendSynth
			completionIndex = self._activeCompletionIndex
			reservedUserIndexes = set(self._reservedUserIndexes)
		isPrivateIndex = (
			isinstance(indexValue, int)
			and 60000 <= indexValue <= 65000
			and indexValue not in reservedUserIndexes
		)
		if isPrivateIndex:
			if synth is activeSynth and completionIndex is not None and indexValue == completionIndex:
				with self._queueLock:
					backendName = self._activeBackendName
					self._activeCompletionIndexReached = True
				log.debug(
					"Dual IBM/SAPI5: reached %s private completion index=%d; waiting for backend audio done"
					% (backendName, completionIndex)
				)
				with self._queueLock:
					doneAlreadySeen = self._activeDoneSeen
				if doneAlreadySeen:
					self._maybeCompleteActiveAfterSignals(synth, completionIndex)
			else:
				log.debug(
					"Dual IBM/SAPI5: ignored stale private completion index=%s active=%s"
					% (indexValue, completionIndex)
				)
			return
		# Preserve genuine NVDA/user indexes unchanged.
		synthIndexReached.notify(synth=self, index=index)

	def _isCancelBarrierActive(self):
		with self._queueLock:
			return self._cancelBarrierSynth is not None

	def _cancelBarrierDelayMs(self, backendName):
		if backendName == "nonLatin":
			return self._cancelBarrierNonLatinMs
		return self._cancelBarrierLatinMs

	def _armCancelBarrier(self, synth, backendName, reason="cancel"):
		if synth is None:
			return
		with self._queueLock:
			if self._cancelBarrierSynth is synth:
				return
			oldTimer = self._cancelBarrierTimer
			self._cancelBarrierToken += 1
			token = self._cancelBarrierToken
			self._cancelBarrierSynth = synth
			self._cancelBarrierBackendName = backendName
			self._cancelBarrierDoneSeen = False
			self._cancelBarrierReleasePending = False
			delayMs = self._cancelBarrierDelayMs(backendName)
			self._cancelBarrierTimer = None
		if oldTimer is not None:
			try:
				oldTimer.cancel()
			except Exception:
				pass
		try:
			synth.cancel()
		except Exception:
			log.debugWarning("Dual IBM/SAPI5: backend cancel failed while arming ownership barrier", exc_info=True)
		log.debug(
			"Dual IBM/SAPI5: armed %s cancel barrier for %d ms reason=%s"
			% (backendName, delayMs, reason)
		)

		def releaseBarrier():
			with self._queueLock:
				if token != self._cancelBarrierToken or self._isTerminating:
					return
				self._cancelBarrierTimer = None
				if self._cancelBarrierSynth is not synth:
					return
				self._cancelBarrierSynth = None
				self._cancelBarrierBackendName = None
				self._cancelBarrierDoneSeen = False
				self._cancelBarrierReleasePending = False
				generation = self._speechGeneration
				hasPendingSpeech = bool(self._queue)
			log.debug(
				"Dual IBM/SAPI5: released %s cancel barrier; pendingSpeech=%s"
				% (backendName, hasPendingSpeech)
			)
			if hasPendingSpeech:
				self._speakNextSegment(generation)

		timer = threading.Timer(float(delayMs) / 1000.0, releaseBarrier)
		timer.daemon = True
		with self._queueLock:
			if token != self._cancelBarrierToken:
				return
			self._cancelBarrierTimer = timer
		timer.start()


	def _requestHeadingBarrierReleaseIfDone(self):
		"""Release a completed cancel barrier quickly for pending heading navigation."""
		with self._queueLock:
			if not self._currentSpeechIsHeading:
				return
			synth = self._cancelBarrierSynth
			backendName = self._cancelBarrierBackendName
			if synth is None or not self._cancelBarrierDoneSeen or self._cancelBarrierReleasePending:
				return
			self._cancelBarrierReleasePending = True
			token = self._cancelBarrierToken
			oldTimer = self._cancelBarrierTimer
			delayMs = (
				self._headingCancelDoneDrainNonLatinMs
				if backendName == "nonLatin"
				else self._headingCancelDoneDrainLatinMs
			)

		if oldTimer is not None:
			try:
				oldTimer.cancel()
			except Exception:
				pass

		def releaseAfterDone():
			with self._queueLock:
				if token != self._cancelBarrierToken or self._isTerminating:
					return
				if self._cancelBarrierSynth is not synth:
					return
				self._cancelBarrierTimer = None
				self._cancelBarrierSynth = None
				self._cancelBarrierBackendName = None
				self._cancelBarrierDoneSeen = False
				self._cancelBarrierReleasePending = False
				generation = self._speechGeneration
				hasPendingSpeech = bool(self._queue)
			log.debug(
				"Dual IBM/SAPI5: released %s heading cancel barrier %d ms after backend done; pendingSpeech=%s"
				% (backendName, delayMs, hasPendingSpeech)
			)
			if hasPendingSpeech:
				self._speakNextSegment(generation)

		timer = threading.Timer(float(delayMs) / 1000.0, releaseAfterDone)
		timer.daemon = True
		with self._queueLock:
			if token != self._cancelBarrierToken or self._cancelBarrierSynth is not synth:
				self._cancelBarrierReleasePending = False
				return
			self._cancelBarrierTimer = timer
		timer.start()


	def _cancelBackends(self):
		for backend in (getattr(self, "_latinSynth", None), getattr(self, "_nonLatinSynth", None)):
			try:
				backend.cancel()
			except Exception:
				pass

	def _cancelNextSegmentTimer(self):
		with self._queueLock:
			timer = getattr(self, "_nextSegmentTimer", None)
			deferredDoneTimer = getattr(self, "_deferredDoneTimer", None)
			self._nextSegmentTimer = None
			self._deferredDoneTimer = None
		for pendingTimer in (timer, deferredDoneTimer):
			if pendingTimer is not None:
				try:
					pendingTimer.cancel()
				except Exception:
					pass

	def cancel(self):
		self._cancelNextSegmentTimer()
		with self._queueLock:
			previousActiveSynth = self._activeBackendSynth
			previousActiveName = self._activeBackendName
			previousWasFastLatin = self._currentSpeechFastLatin
			barrierAlreadyActive = self._cancelBarrierSynth is not None
			self._speechGeneration += 1
			self._queue = []
			self._currentSpeechFastLatin = False
			self._currentSpeechIsHeading = False
			self._activeBackendName = None
			self._activeBackendSynth = None
			self._activeCompletionIndex = None
			self._activeCompletionIndexReached = False
			self._activeDoneSeen = False
			self._activeEarliestNextTime = 0.0
			self._activeSegmentStartedAt = 0.0
			self._activeSegmentMinDoneAt = 0.0
			self._activeSegmentText = u""
		if previousActiveSynth is not None and previousWasFastLatin and previousActiveSynth is getattr(self, "_latinSynth", None):
			try:
				previousActiveSynth.cancel()
			except Exception:
				log.debugWarning("Dual IBM/SAPI5: fast Latin cancel failed", exc_info=True)
			with self._queueLock:
				self._latinFastIgnoreDoneUntil = time.time() + 0.25
			log.debug("Dual IBM/SAPI5: fast Latin cancel; skipped 220 ms ownership barrier")
			return
		if previousActiveSynth is not None:
			self._armCancelBarrier(previousActiveSynth, previousActiveName, reason="NVDA cancel")
		elif barrierAlreadyActive:
			log.debug("Dual IBM/SAPI5: cancel received while prior backend is already inside ownership barrier")

	def pause(self, switch):
		for backend in (getattr(self, "_latinSynth", None), getattr(self, "_nonLatinSynth", None)):
			try:
				backend.pause(switch)
			except Exception:
				pass

	def terminate(self):
		self._isTerminating = True
		self._cancelNextSegmentTimer()
		with self._queueLock:
			barrierTimer = self._cancelBarrierTimer
			self._cancelBarrierTimer = None
			self._cancelBarrierSynth = None
			self._cancelBarrierBackendName = None
			self._cancelBarrierDoneSeen = False
			self._cancelBarrierReleasePending = False
		if barrierTimer is not None:
			try:
				barrierTimer.cancel()
			except Exception:
				pass
		self._unregisterNotifications()
		for backend in (getattr(self, "_latinSynth", None), getattr(self, "_nonLatinSynth", None)):
			try:
				backend.terminate()
			except Exception:
				pass
