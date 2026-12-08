# -*- coding: UTF-8 -*-
"""Private 32-bit SAPI5 bridge used by the Dual IBM TTS / SAPI5 synthesizer.

NVDA 2026 is a 64-bit process. Some CJK SAPI5 voices are still registered only
for 32-bit clients. This helper keeps a 32-bit Windows PowerShell process alive
and talks to SAPI.SpVoice over a small JSON-lines protocol.
"""

from collections import OrderedDict
import json
import os
import subprocess
import threading

from logHandler import log
from synthDriverHandler import VoiceInfo, synthDoneSpeaking, synthIndexReached


class Sapi5_32Bridge(object):
	"""Minimal SynthDriver-like object backed by a persistent 32-bit SAPI5 host."""

	def __init__(self, startupTimeout=8.0):
		self._process = None
		self._writeLock = threading.RLock()
		self._stateLock = threading.RLock()
		self._readyEvent = threading.Event()
		self._voices = OrderedDict()
		self._voice = ""
		self._rate = 50
		self._pitch = 50
		self._volume = 100
		self._lastIndex = None
		self._serial = 0
		self._activeSerial = 0
		self._terminated = False
		self._startupError = None
		self._readerThread = None
		self._stderrThread = None
		self._launchHost()
		if not self._readyEvent.wait(float(startupTimeout)):
			self.terminate()
			raise RuntimeError("Timed out starting the 32-bit SAPI5 host")
		if self._startupError:
			message = self._startupError
			self.terminate()
			raise RuntimeError(message)
		if not self._voices:
			self.terminate()
			raise RuntimeError("No 32-bit SAPI5 voices were found")
		if not self._voice:
			self._voice = next(iter(self._voices))

	@classmethod
	def check(cls):
		return os.path.isfile(cls._getPowerShellPath()) and os.path.isfile(cls._getHostScriptPath())

	@staticmethod
	def _getPowerShellPath():
		systemRoot = os.environ.get("SystemRoot", r"C:\Windows")
		return os.path.join(systemRoot, "SysWOW64", "WindowsPowerShell", "v1.0", "powershell.exe")

	@staticmethod
	def _getHostScriptPath():
		return os.path.join(os.path.dirname(os.path.abspath(__file__)), "sapi5_32_host.ps1")

	def _launchHost(self):
		powerShell = self._getPowerShellPath()
		hostScript = self._getHostScriptPath()
		if not os.path.isfile(powerShell):
			raise RuntimeError("32-bit Windows PowerShell was not found: %s" % powerShell)
		if not os.path.isfile(hostScript):
			raise RuntimeError("32-bit SAPI5 host script was not found: %s" % hostScript)
		creationFlags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
		self._process = subprocess.Popen(
			[
				powerShell,
				"-NoLogo",
				"-NoProfile",
				"-STA",
				"-NonInteractive",
				"-ExecutionPolicy",
				"Bypass",
				"-File",
				hostScript,
			],
			stdin=subprocess.PIPE,
			stdout=subprocess.PIPE,
			stderr=subprocess.PIPE,
			text=True,
			encoding="utf-8",
			errors="replace",
			bufsize=1,
			creationflags=creationFlags,
		)
		self._readerThread = threading.Thread(target=self._readerLoop, name="DualSapi5_32Reader", daemon=True)
		self._readerThread.start()
		self._stderrThread = threading.Thread(target=self._stderrLoop, name="DualSapi5_32Stderr", daemon=True)
		self._stderrThread.start()

	def _readerLoop(self):
		try:
			stream = getattr(self._process, "stdout", None)
			if stream is None:
				raise RuntimeError("32-bit SAPI5 host stdout is unavailable")
			for rawLine in stream:
				line = rawLine.strip()
				if not line:
					continue
				try:
					message = json.loads(line)
				except Exception:
					log.debugWarning("Dual IBM/SAPI5: invalid 32-bit SAPI5 host response: %r" % line)
					continue
				self._handleMessage(message)
		except Exception as e:
			if not self._terminated:
				log.error("Dual IBM/SAPI5: 32-bit SAPI5 host reader failed", exc_info=True)
				self._startupError = str(e)
		finally:
			self._readyEvent.set()

	def _stderrLoop(self):
		try:
			stream = getattr(self._process, "stderr", None)
			if stream is None:
				return
			for rawLine in stream:
				line = rawLine.strip()
				if line and not self._terminated:
					log.debugWarning("Dual IBM/SAPI5 32-bit host: %s" % line)
		except Exception:
			pass

	def _handleMessage(self, message):
		event = str(message.get("event", ""))
		if event == "ready":
			voices = OrderedDict()
			for item in message.get("voices", []) or []:
				try:
					voiceId = str(item.get("id", ""))
					if not voiceId:
						continue
					name = str(item.get("name", voiceId))
					language = item.get("language") or None
					voices[voiceId] = VoiceInfo(voiceId, name, language)
				except Exception:
					continue
			with self._stateLock:
				self._voices = voices
				self._voice = str(message.get("voice", "") or "")
			self._readyEvent.set()
			return
		if event == "accepted":
			try:
				serial = int(message.get("serial", 0))
			except Exception:
				serial = 0
			log.debug("Dual IBM/SAPI5: 32-bit compatibility host accepted serial=%d" % serial)
			return
		if event == "started":
			try:
				serial = int(message.get("serial", 0))
			except Exception:
				serial = 0
			log.debug("Dual IBM/SAPI5: 32-bit compatibility host started serial=%d" % serial)
			return
		if event == "error":
			error = str(message.get("message", "32-bit SAPI5 host error"))
			if not self._readyEvent.is_set():
				self._startupError = error
				self._readyEvent.set()
			log.error("Dual IBM/SAPI5: 32-bit SAPI5 host error: %s" % error)
			return
		if event == "index":
			try:
				serial = int(message.get("serial", 0))
				index = int(message.get("index"))
			except Exception:
				return
			with self._stateLock:
				if serial != self._activeSerial:
					return
				self._lastIndex = index
			synthIndexReached.notify(synth=self, index=index)
			return
		if event == "done":
			try:
				serial = int(message.get("serial", 0))
			except Exception:
				serial = 0
			with self._stateLock:
				activeSerial = self._activeSerial
				if serial != activeSerial:
					log.debug("Dual IBM/SAPI5: ignored stale 32-bit SAPI5 done serial=%d active=%d" % (serial, activeSerial))
					return
			log.debug("Dual IBM/SAPI5: 32-bit SAPI5 completed serial=%d" % serial)
			synthDoneSpeaking.notify(synth=self)

	def _send(self, message):
		with self._writeLock:
			if self._terminated or self._process is None or self._process.poll() is not None:
				raise RuntimeError("32-bit SAPI5 host is not running")
			stream = self._process.stdin
			if stream is None:
				raise RuntimeError("32-bit SAPI5 host stdin is unavailable")
			stream.write(json.dumps(message, ensure_ascii=True, separators=(",", ":")) + "\n")
			stream.flush()

	@property
	def availableVoices(self):
		with self._stateLock:
			return OrderedDict(self._voices)

	@property
	def voice(self):
		return self._voice

	@voice.setter
	def voice(self, value):
		value = str(value or "")
		if value and value not in self._voices:
			raise LookupError("32-bit SAPI5 voice not found: %s" % value)
		self._send({"command": "setVoice", "voice": value})
		self._voice = value

	@property
	def rate(self):
		return self._rate

	@rate.setter
	def rate(self, value):
		self._rate = self._clamp(value, 0, 100, 50)
		self._send({"command": "settings", "rate": self._rate, "pitch": self._pitch, "volume": self._volume})

	@property
	def pitch(self):
		return self._pitch

	@pitch.setter
	def pitch(self, value):
		self._pitch = self._clamp(value, 0, 100, 50)
		self._send({"command": "settings", "rate": self._rate, "pitch": self._pitch, "volume": self._volume})

	@property
	def volume(self):
		return self._volume

	@volume.setter
	def volume(self, value):
		self._volume = self._clamp(value, 0, 100, 100)
		self._send({"command": "settings", "rate": self._rate, "pitch": self._pitch, "volume": self._volume})

	@property
	def lastIndex(self):
		return self._lastIndex

	@property
	def language(self):
		voiceInfo = self._voices.get(self._voice)
		return getattr(voiceInfo, "language", None) if voiceInfo else None

	@language.setter
	def language(self, value):
		# The selected CJK voice is intentionally fixed; language-change commands
		# from NVDA must not switch this backend away from that configured voice.
		return

	@staticmethod
	def _clamp(value, minimum, maximum, default):
		try:
			value = int(value)
		except Exception:
			return default
		return max(minimum, min(maximum, value))

	@staticmethod
	def _xmlEscape(text):
		return (
			str(text)
			.replace("&", "&amp;")
			.replace("<", "&lt;")
			.replace(">", "&gt;")
			.replace('"', "&quot;")
			.replace("'", "&apos;")
		)

	@classmethod
	def _speechSequenceToXml(cls, speechSequence):
		try:
			from speech.commands import BreakCommand, CharacterModeCommand, IndexCommand, PitchCommand, RateCommand, VolumeCommand
		except ImportError:
			from speech import BreakCommand, CharacterModeCommand, IndexCommand, PitchCommand, RateCommand, VolumeCommand

		parts = ["<sapi>"]
		characterMode = False
		for item in speechSequence:
			if isinstance(item, str):
				text = cls._xmlEscape(item)
				if characterMode:
					parts.append("<spell>%s</spell>" % text)
				else:
					parts.append(text)
			elif isinstance(item, IndexCommand):
				parts.append('<bookmark mark="%s"/>' % int(item.index))
			elif isinstance(item, CharacterModeCommand):
				characterMode = bool(item.state)
			elif isinstance(item, BreakCommand):
				try:
					milliseconds = max(0, int(item.time))
				except Exception:
					milliseconds = 0
				parts.append('<silence msec="%d"/>' % milliseconds)
			elif isinstance(item, PitchCommand):
				# The configured CJK pitch is applied to the complete utterance by the
				# host. Ignore transient NVDA pitch spans rather than emitting malformed
				# stateful SAPI XML tags.
				continue
			elif isinstance(item, RateCommand):
				# The persistent host owns the configured base rate. Avoid changing it
				# globally for transient NVDA command spans.
				continue
			elif isinstance(item, VolumeCommand):
				continue
			else:
				# LangChangeCommand and unsupported metadata are intentionally ignored;
				# this backend is dedicated to the configured CJK voice.
				continue
		parts.append("</sapi>")
		return "".join(parts)

	def speak(self, speechSequence):
		xml = self._speechSequenceToXml(speechSequence)
		with self._stateLock:
			self._serial += 1
			serial = self._serial
			self._activeSerial = serial
			self._lastIndex = None
		log.debug("Dual IBM/SAPI5: queued 32-bit SAPI5 speech serial=%d xmlChars=%d" % (serial, len(xml)))
		self._send({
			"command": "speak",
			"serial": serial,
			"xml": xml,
			"rate": self._rate,
			"pitch": self._pitch,
			"volume": self._volume,
		})

	def cancel(self):
		with self._stateLock:
			self._serial += 1
			self._activeSerial = self._serial
		try:
			self._send({"command": "cancel"})
		except Exception:
			if not self._terminated:
				raise

	def pause(self, switch):
		self._send({"command": "pause", "pause": bool(switch)})

	def terminate(self):
		if self._terminated:
			return
		self._terminated = True
		process = self._process
		self._process = None
		if process is None:
			return
		try:
			if process.poll() is None and process.stdin is not None:
				try:
					process.stdin.write('{"command":"quit"}\n')
					process.stdin.flush()
				except Exception:
					pass
			try:
				process.wait(timeout=1.0)
			except Exception:
				try:
					process.terminate()
				except Exception:
					pass
			try:
				process.wait(timeout=1.0)
			except Exception:
				try:
					process.kill()
				except Exception:
					pass
		finally:
			for streamName in ("stdin", "stdout", "stderr"):
				try:
					stream = getattr(process, streamName, None)
					if stream:
						stream.close()
				except Exception:
					pass


def enumerate_32bit_sapi5_voices():
	"""Return OrderedDict[str, VoiceInfo] from a temporary 32-bit SAPI5 host."""
	bridge = Sapi5_32Bridge()
	try:
		return bridge.availableVoices
	finally:
		bridge.terminate()
