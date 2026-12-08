# -*- coding: UTF-8 -*-
# A part of Dual Voice for NVDA
# Copyright (C) 2015-2026 Seyed Mahmood Taghavi-Shahri
# https://mahmood-taghavi.github.io/dual_voice/
# This file is covered by the GNU General Public License version 3.
# See the file COPYING for more details.

from synthDrivers import _realtime
from . import _dualvoice


def nlp(text):
	"""Wrap the secondary-voice runs of ``text`` in SAPI 5 XML.

	Only the secondary voice is wrapped; the primary voice inherits NVDA's
	normal rate/pitch/volume (applied by the base driver), so its runs are
	left as plain text.
	"""
	secondVoice = _realtime.sapi5SecondVoice
	if secondVoice == "":
		# No explicit secondary voice: fall back to the primary voice's name
		# attribute so both runs use the same voice.
		try:
			index = _realtime.list_VoiceID.index(_realtime.primaryVoiceID)
			secondVoice = _realtime.list_VoiceAttribName[index]
		except (ValueError, IndexError):
			return text

	# Safety guard: if the chosen secondary voice is not one of the voices this
	# (same-bitness) SAPI engine can actually see, don't emit a
	# `required="Name=..."` tag that SAPI would reject. Read everything in the
	# primary voice instead. This is what happens if a 32-bit voice is somehow
	# configured on 64-bit NVDA: it simply won't be visible here.
	if secondVoice not in _realtime.list_VoiceAttribName:
		return text

	secondVolume = str(_realtime.sapi5SecondVolume)
	secondRate = str(round((_realtime.sapi5SecondRate - 50) / 5))
	secondPitch = str(round((_realtime.sapi5SecondPitch - 50) / 5))
	latinPriority = _realtime.sapi5NonLatinPriority == False  # noqa: E712
	considerContext = _realtime.sapi5ConsiderContext

	secondStartTag = (
		'<voice required="Name=' + secondVoice + '">'
		'<volume level="' + secondVolume + '">'
		'<rate absspeed="' + secondRate + '">'
		'<pitch absmiddle="' + secondPitch + '">'
	)
	secondEndTag = "</pitch></rate></volume></voice>"

	# The primary voice is not wrapped.
	primaryStartTag = ""
	primaryEndTag = ""

	if _realtime.sapi5SecondIsLatin == False:  # noqa: E712
		# Secondary voice reads the non-Latin runs.
		return _dualvoice.nlp(
			text, latinPriority, considerContext,
			secondStartTag, secondEndTag, primaryStartTag, primaryEndTag,
		)
	else:
		# Secondary voice reads the Latin runs.
		return _dualvoice.nlp(
			text, latinPriority, considerContext,
			primaryStartTag, primaryEndTag, secondStartTag, secondEndTag,
		)
