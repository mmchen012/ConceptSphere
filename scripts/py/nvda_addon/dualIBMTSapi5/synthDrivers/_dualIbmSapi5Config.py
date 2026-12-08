# -*- coding: UTF-8 -*-
"""Shared configuration helpers for the Dual IBM TTS / SAPI5 add-on."""

import os

_CONFIG_FILE_NAME = "dual_ibm_sapi5.ini"
_KEY_VOICE = "voice"
_KEY_RATE = "rate"
_KEY_PITCH = "pitch"
_KEY_VOLUME = "volume"
_KEY_NUMBER_SYNTH = "numberSynth"
_KEY_EMBEDDED_NUMBER_MODE = "embeddedNumberMode"
_DEFAULTS = {
	_KEY_VOICE: "",
	_KEY_RATE: 50,
	_KEY_PITCH: 50,
	_KEY_VOLUME: 100,
	_KEY_NUMBER_SYNTH: "latin",
	_KEY_EMBEDDED_NUMBER_MODE: "strict",
}


def _get_config_path():
	try:
		import globalVars
		configPath = getattr(getattr(globalVars, "appArgs", None), "configPath", None)
		if configPath:
			return os.path.join(configPath, _CONFIG_FILE_NAME)
	except Exception:
		pass
	return os.path.join(os.path.expanduser("~"), _CONFIG_FILE_NAME)


def get_config_path():
	return _get_config_path()


def _to_int(value, default, minimum=0, maximum=100):
	try:
		value = int(value)
	except Exception:
		return default
	if value < minimum:
		return minimum
	if value > maximum:
		return maximum
	return value


def read_cjk_config():
	settings = dict(_DEFAULTS)
	path = _get_config_path()
	try:
		with open(path, "r", encoding="utf-8") as f:
			for line in f:
				line = line.strip()
				if not line or line.startswith("#") or "=" not in line:
					continue
				key, value = line.split("=", 1)
				key = key.strip().lower()
				value = value.strip()
				if key == _KEY_VOICE:
					settings[_KEY_VOICE] = value
				elif key == _KEY_RATE:
					settings[_KEY_RATE] = _to_int(value, _DEFAULTS[_KEY_RATE])
				elif key == _KEY_PITCH:
					settings[_KEY_PITCH] = _to_int(value, _DEFAULTS[_KEY_PITCH])
				elif key == _KEY_VOLUME:
					settings[_KEY_VOLUME] = _to_int(value, _DEFAULTS[_KEY_VOLUME])
				elif key == _KEY_NUMBER_SYNTH:
					value = value.lower()
					if value in ("latin", "cjk", "nonlatin"):
						settings[_KEY_NUMBER_SYNTH] = "cjk" if value in ("cjk", "nonlatin") else "latin"
				elif key == _KEY_EMBEDDED_NUMBER_MODE:
					value = value.lower()
					if value in ("cjk", "smooth", "strict", "latin", "number"):
						settings[_KEY_EMBEDDED_NUMBER_MODE] = "strict" if value in ("strict", "latin", "number") else "cjk"
	except IOError:
		pass
	except Exception:
		pass
	return settings


def read_cjk_voice():
	voice = read_cjk_config().get(_KEY_VOICE, "")
	return voice or None


def read_cjk_settings():
	return read_cjk_config()


def write_cjk_config(voiceId=None, rate=None, pitch=None, volume=None, numberSynth=None, embeddedNumberMode=None):
	current = read_cjk_config()
	if voiceId is not None:
		current[_KEY_VOICE] = voiceId or ""
	if rate is not None:
		current[_KEY_RATE] = _to_int(rate, _DEFAULTS[_KEY_RATE])
	if pitch is not None:
		current[_KEY_PITCH] = _to_int(pitch, _DEFAULTS[_KEY_PITCH])
	if volume is not None:
		current[_KEY_VOLUME] = _to_int(volume, _DEFAULTS[_KEY_VOLUME])
	if numberSynth is not None:
		numberSynth = str(numberSynth).strip().lower()
		if numberSynth in ("latin", "cjk", "nonlatin"):
			current[_KEY_NUMBER_SYNTH] = "cjk" if numberSynth in ("cjk", "nonlatin") else "latin"
	if embeddedNumberMode is not None:
		embeddedNumberMode = str(embeddedNumberMode).strip().lower()
		if embeddedNumberMode in ("cjk", "smooth", "strict", "latin", "number"):
			current[_KEY_EMBEDDED_NUMBER_MODE] = "strict" if embeddedNumberMode in ("strict", "latin", "number") else "cjk"
	path = _get_config_path()
	folder = os.path.dirname(path)
	if folder and not os.path.isdir(folder):
		os.makedirs(folder)
	with open(path, "w", encoding="utf-8") as f:
		f.write("# Dual IBM TTS / SAPI5 configuration\n")
		f.write("%s=%s\n" % (_KEY_VOICE, current[_KEY_VOICE]))
		f.write("%s=%s\n" % (_KEY_RATE, current[_KEY_RATE]))
		f.write("%s=%s\n" % (_KEY_PITCH, current[_KEY_PITCH]))
		f.write("%s=%s\n" % (_KEY_VOLUME, current[_KEY_VOLUME]))
		f.write("%s=%s\n" % (_KEY_NUMBER_SYNTH, current[_KEY_NUMBER_SYNTH]))
		f.write("%s=%s\n" % (_KEY_EMBEDDED_NUMBER_MODE, current[_KEY_EMBEDDED_NUMBER_MODE]))
	return path


def write_cjk_voice(voiceId):
	return write_cjk_config(voiceId=voiceId)
