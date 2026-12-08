# -*- coding: UTF-8 -*-
"""Tools menu configuration UI for Dual IBM TTS / SAPI5."""

import wx

import globalPluginHandler
from logHandler import log

try:
	import addonHandler
	addonHandler.initTranslation()
except Exception:
	_ = lambda s: s


def _get_main_frame():
	try:
		import gui
		return gui.mainFrame
	except Exception:
		return None


def _get_sys_tray_icon():
	frame = _get_main_frame()
	try:
		return frame.sysTrayIcon
	except Exception:
		return None


def _get_tools_menu():
	sysTrayIcon = _get_sys_tray_icon()
	try:
		return sysTrayIcon.toolsMenu
	except Exception:
		return None


def _message(parent, text, caption=None, style=wx.OK | wx.ICON_INFORMATION):
	try:
		import gui
		try:
			gui.mainFrame.prePopup()
		except Exception:
			pass
		try:
			wx.MessageBox(text, caption or _(u"Dual IBM TTS / 32-bit SAPI5"), style, parent)
		finally:
			try:
				gui.mainFrame.postPopup()
			except Exception:
				pass
	except Exception:
		log.info("Dual IBM/SAPI5: %s" % text)


def _xml_escape(text):
	return (
		text.replace("&", "&amp;")
		.replace("<", "&lt;")
		.replace(">", "&gt;")
		.replace('"', "&quot;")
		.replace("'", "&apos;")
	)


def _nvda_percent_to_sapi_rate(value):
	try:
		value = int(value)
	except Exception:
		value = 50
	if value < 0:
		value = 0
	if value > 100:
		value = 100
	return int(round((value - 50) / 5.0))


def _nvda_percent_to_sapi_pitch(value):
	try:
		value = int(value)
	except Exception:
		value = 50
	if value < 0:
		value = 0
	if value > 100:
		value = 100
	return int(round((value - 50) / 5.0))


def _create_32bit_sapi5_backend():
	"""Create the same 32-bit SAPI5 backend preferred by the synth driver."""
	try:
		from synthDrivers import sapi5_32
		driverClass = sapi5_32.SynthDriver
		if not hasattr(driverClass, "check") or driverClass.check():
			backend = driverClass()
			log.debug("Dual IBM/SAPI5: CJK dialog using NVDA native 32-bit SAPI5 proxy")
			return backend
	except Exception:
		log.warning("Dual IBM/SAPI5: CJK dialog native 32-bit SAPI5 proxy unavailable; using compatibility bridge", exc_info=True)
	from synthDrivers._sapi5_32_bridge import Sapi5_32Bridge
	return Sapi5_32Bridge()


def _get_sapi5_voices():
	"""Return real 32-bit SAPI5 voices as (description, tokenId, None) tuples."""
	voices = []
	backend = None
	try:
		backend = _create_32bit_sapi5_backend()
		for tokenId, info in backend.availableVoices.items():
			voices.append((getattr(info, "name", tokenId), tokenId, None))
	except Exception:
		log.error("Dual IBM/SAPI5: could not enumerate 32-bit SAPI5 voices", exc_info=True)
	finally:
		if backend is not None:
			try:
				backend.terminate()
			except Exception:
				pass
	return voices


class CjkVoiceDialog(wx.Dialog):
	def __init__(self, parent, voices, currentConfig):
		super(CjkVoiceDialog, self).__init__(parent, title=_(u"Dual IBM TTS / 32-bit SAPI5 CJK voice settings"))
		self._voices = voices
		self._previewVoice = None
		mainSizer = wx.BoxSizer(wx.VERTICAL)

		voiceLabelText = _(u"CJK SAPI5 voice")
		voiceLabel = wx.StaticText(self, label=voiceLabelText + u":")
		mainSizer.Add(voiceLabel, 0, wx.ALL, 5)
		self.voiceChoice = wx.Choice(self, choices=[description for description, tokenId, token in voices])
		self._makeControlAccessible(self.voiceChoice, voiceLabelText)
		selection = 0
		currentVoice = currentConfig.get("voice") or ""
		for index, (description, tokenId, token) in enumerate(voices):
			if tokenId == currentVoice:
				selection = index
				break
		self.voiceChoice.SetSelection(selection)
		mainSizer.Add(self.voiceChoice, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)
		try:
			voiceLabel.SetLabelFor(self.voiceChoice)
		except Exception:
			pass
		self.voiceChoice.Bind(wx.EVT_CHOICE, self.onPreview)

		self.rateSlider = self._addSlider(mainSizer, _(u"CJK rate"), currentConfig.get("rate", 50))
		self.pitchSlider = self._addSlider(mainSizer, _(u"CJK pitch"), currentConfig.get("pitch", 50))
		self.volumeSlider = self._addSlider(mainSizer, _(u"CJK volume"), currentConfig.get("volume", 100))

		numberLabelText = _(u"Speak numbers with")
		numberLabel = wx.StaticText(self, label=numberLabelText + u":")
		mainSizer.Add(numberLabel, 0, wx.ALL, 5)
		self.numberSynthChoice = wx.Choice(self, choices=[_(u"Latin / IBM TTS"), _(u"CJK / SAPI5")])
		self._makeControlAccessible(self.numberSynthChoice, numberLabelText)
		self.numberSynthChoice.SetSelection(1 if str(currentConfig.get("numberSynth", "latin")).lower() in ("cjk", "nonlatin") else 0)
		try:
			numberLabel.SetLabelFor(self.numberSynthChoice)
		except Exception:
			pass
		self.numberSynthChoice.Bind(wx.EVT_CHOICE, self.onPreview)
		mainSizer.Add(self.numberSynthChoice, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)

		embeddedLabelText = _(u"Embedded numbers in CJK text")
		embeddedLabel = wx.StaticText(self, label=embeddedLabelText + u":")
		mainSizer.Add(embeddedLabel, 0, wx.ALL, 5)
		self.embeddedNumberChoice = wx.Choice(self, choices=[_(u"Keep with CJK voice for smoother speech"), _(u"Always follow number synth setting")])
		self._makeControlAccessible(self.embeddedNumberChoice, embeddedLabelText)
		self.embeddedNumberChoice.SetSelection(1 if str(currentConfig.get("embeddedNumberMode", "strict")).lower() in ("strict", "latin", "number") else 0)
		try:
			embeddedLabel.SetLabelFor(self.embeddedNumberChoice)
		except Exception:
			pass
		self.embeddedNumberChoice.Bind(wx.EVT_CHOICE, self.onPreview)
		mainSizer.Add(self.embeddedNumberChoice, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)

		previewButton = wx.Button(self, label=_(u"Preview CJK voice"))
		self._makeControlAccessible(previewButton, _(u"Preview CJK voice"))
		previewButton.Bind(wx.EVT_BUTTON, self.onPreview)
		mainSizer.Add(previewButton, 0, wx.ALL, 5)

		buttonSizer = self.CreateSeparatedButtonSizer(wx.OK | wx.CANCEL)
		if buttonSizer:
			mainSizer.Add(buttonSizer, 0, wx.EXPAND | wx.ALL, 5)
		self.SetSizerAndFit(mainSizer)
		self.CentreOnScreen()

	def _makeControlAccessible(self, control, name):
		try:
			control.SetName(name)
		except Exception:
			pass
		try:
			control.SetToolTip(name)
		except Exception:
			pass

	def _announceControlFocus(self, event, name, control):
		try:
			value = control.GetValue()
			try:
				import ui
				ui.message(u"%s %s" % (name, value))
			except Exception:
				pass
		except Exception:
			pass
		event.Skip()

	def _addSlider(self, sizer, label, value):
		labelCtrl = wx.StaticText(self, label=label + u":")
		sizer.Add(labelCtrl, 0, wx.ALL, 5)
		try:
			value = int(value)
		except Exception:
			value = 50
		if value < 0:
			value = 0
		if value > 100:
			value = 100
		slider = wx.Slider(
			self,
			value=value,
			minValue=0,
			maxValue=100,
			style=wx.SL_HORIZONTAL | wx.SL_LABELS,
		)
		self._makeControlAccessible(slider, label)
		try:
			labelCtrl.SetLabelFor(slider)
		except Exception:
			pass
		slider.Bind(wx.EVT_SET_FOCUS, lambda evt, name=label, ctrl=slider: self._announceControlFocus(evt, name, ctrl))
		slider.Bind(wx.EVT_SLIDER, self.onPreview)
		slider.Bind(wx.EVT_SCROLL_THUMBRELEASE, self.onPreview)
		sizer.Add(slider, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)
		return slider

	def _getSelectedVoice(self):
		selectedIndex = self.voiceChoice.GetSelection()
		if selectedIndex < 0:
			selectedIndex = 0
		return self._voices[selectedIndex]

	def getValues(self):
		description, tokenId, token = self._getSelectedVoice()
		numberSynth = "cjk" if self.numberSynthChoice.GetSelection() == 1 else "latin"
		embeddedNumberMode = "strict" if self.embeddedNumberChoice.GetSelection() == 1 else "cjk"
		# If numbers are assigned to Latin / IBM TTS, that choice must be
		# authoritative.  Do not let embedded-number smoothing retag them as CJK.
		if numberSynth == "latin":
			embeddedNumberMode = "strict"
		return {
			"description": description,
			"voice": tokenId,
			"rate": int(self.rateSlider.GetValue()),
			"pitch": int(self.pitchSlider.GetValue()),
			"volume": int(self.volumeSlider.GetValue()),
			"numberSynth": numberSynth,
			"embeddedNumberMode": embeddedNumberMode,
		}

	def onPreview(self, evt):
		# Speak the sample immediately with the selected CJK settings.
		# Do not prefix the sample with labels such as "CJK voice preview";
		# changing the values should only speak the preview text itself.
		self._previewCurrentSettings()
		try:
			evt.Skip()
		except Exception:
			pass

	def _previewCurrentSettings(self):
		try:
			description, tokenId, token = self._getSelectedVoice()
			if self._previewVoice is None:
				self._previewVoice = _create_32bit_sapi5_backend()
			self._previewVoice.cancel()
			self._previewVoice.voice = tokenId
			self._previewVoice.rate = int(self.rateSlider.GetValue())
			self._previewVoice.pitch = int(self.pitchSlider.GetValue())
			self._previewVoice.volume = int(self.volumeSlider.GetValue())
			self._previewVoice.speak([u"你好，這是中文語音測試 123。"])
		except Exception:
			log.error("Dual IBM/SAPI5: 32-bit CJK voice preview failed", exc_info=True)
			_message(self, _(u"Could not preview the 32-bit CJK voice. See the NVDA log for details."), style=wx.OK | wx.ICON_ERROR)

	def Destroy(self):
		try:
			if self._previewVoice is not None:
				self._previewVoice.cancel()
				self._previewVoice.terminate()
		except Exception:
			pass
		self._previewVoice = None
		return super(CjkVoiceDialog, self).Destroy()



class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	def __init__(self):
		super(GlobalPlugin, self).__init__()
		self._menuItem = None
		self._boundTargets = []
		try:
			wx.CallAfter(self._installMenuItem)
		except Exception:
			self._installMenuItem()

	def _installMenuItem(self):
		toolsMenu = _get_tools_menu()
		frame = _get_main_frame()
		sysTrayIcon = _get_sys_tray_icon()
		if toolsMenu is None or frame is None:
			log.debugWarning("Dual IBM/SAPI5: Tools menu not available yet")
			return
		if self._menuItem is not None:
			return
		try:
			self._menuItem = toolsMenu.Append(
				wx.ID_ANY,
				_(u"Dual IBM TTS / 32-bit SAPI5: Configure CJK voice..."),
				_(u"Choose and preview the 32-bit SAPI5 voice, rate, pitch, and volume used for CJK and other non-Latin text."),
			)
			for target in (sysTrayIcon, frame):
				if target is None:
					continue
				try:
					target.Bind(wx.EVT_MENU, self.onConfigureCjkVoice, self._menuItem)
					self._boundTargets.append(target)
				except Exception:
					log.debugWarning("Dual IBM/SAPI5: could not bind Tools menu item", exc_info=True)
			log.info("Dual IBM/SAPI5: installed CJK voice configuration Tools menu item")
		except Exception:
			log.error("Dual IBM/SAPI5: could not add Tools menu item", exc_info=True)

	def terminate(self):
		try:
			if self._menuItem is not None:
				for target in self._boundTargets:
					try:
						target.Unbind(wx.EVT_MENU, source=self._menuItem)
					except Exception:
						pass
		except Exception:
			pass
		super(GlobalPlugin, self).terminate()

	def onConfigureCjkVoice(self, evt):
		try:
			log.info("Dual IBM/SAPI5: Configure CJK voice menu item activated")
			wx.CallAfter(self._showConfigureCjkVoiceDialog)
		except Exception:
			log.error("Dual IBM/SAPI5: failed to start CJK voice dialog", exc_info=True)
			_message(_get_main_frame(), _(u"Could not open the CJK voice dialog. See the NVDA log for details."), style=wx.OK | wx.ICON_ERROR)

	def _showConfigureCjkVoiceDialog(self):
		parent = _get_main_frame()
		try:
			from synthDrivers._dualIbmSapi5Config import read_cjk_config, write_cjk_config
			voices = _get_sapi5_voices()
			if not voices:
				_message(
					parent,
					_(u"No 32-bit SAPI5 voices were found. Install a 32-bit Windows SAPI5 Chinese, Japanese, or Korean voice and restart NVDA."),
					style=wx.OK | wx.ICON_WARNING,
				)
				return
			dialog = CjkVoiceDialog(parent, voices, read_cjk_config())
			try:
				try:
					import gui
					gui.mainFrame.prePopup()
				except Exception:
					pass
				try:
					if dialog.ShowModal() != wx.ID_OK:
						return
				finally:
					try:
						import gui
						gui.mainFrame.postPopup()
					except Exception:
						pass
				values = dialog.getValues()
				path = write_cjk_config(
					voiceId=values["voice"],
					rate=values["rate"],
					pitch=values["pitch"],
					volume=values["volume"],
					numberSynth=values["numberSynth"],
					embeddedNumberMode=values["embeddedNumberMode"],
				)
			finally:
				dialog.Destroy()
			_message(
				parent,
				_(u"CJK settings saved.\n\nVoice: %s\nRate: %d\nPitch: %d\nVolume: %d\nNumbers: %s\nEmbedded numbers: %s\n\nConfiguration file:\n%s\n\nRestart NVDA, or switch away from and back to the Dual IBM TTS / SAPI5 synthesizer, for the change to take effect.") % (
					values["description"],
					values["rate"],
					values["pitch"],
					values["volume"],
					_(u"CJK / SAPI5") if values["numberSynth"] == "cjk" else _(u"Latin / IBM TTS"),
					_(u"keep with CJK voice") if values["embeddedNumberMode"] == "cjk" else _(u"always follow number synth setting"),
					path,
				),
			)
		except Exception:
			log.error("Dual IBM/SAPI5: CJK voice dialog failed", exc_info=True)
			_message(parent, _(u"Could not open the CJK voice dialog. See the NVDA log for details."), style=wx.OK | wx.ICON_ERROR)
