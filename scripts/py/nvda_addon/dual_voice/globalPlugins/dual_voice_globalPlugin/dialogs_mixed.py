# -*- coding: UTF-8 -*-
# A part of Dual Voice for NVDA - 32-bit SAPI 5 bridge.
# Copyright (C) 2026 Seyed Mahmood Taghavi-Shahri
# This file is covered by the GNU General Public License version 3.
#
# Settings dialog for the mixed 64-bit + 32-bit driver (dual_sapi5_mixed).
# Unlike the single-engine dialog, the SECONDARY voice dropdown is populated
# from the 32-bit voice list reported by the helper, and the selected voice's
# Id (not its name attribute) is stored - the helper selects voices by Id.
#
# Wire this the same way the existing dialog is opened from the global plugin,
# choosing this dialog when the active synth is "dual_sapi5_mixed".

import wx
import gui
import addonHandler
import synthDriverHandler

addonHandler.initTranslation()

_MIXED = "dual_sapi5_mixed"


def _mixed_synth():
    synth = synthDriverHandler.getSynth()
    return synth if synth and synth.name == _MIXED else None


class DualVoiceMixedSettingsDialog(gui.SettingsDialog):
    # Translators: title of the mixed-mode Dual Voice settings dialog.
    title = _("Dual Voice (64-bit + 32-bit) settings")

    def makeSettings(self, sizer):
        synth = _mixed_synth()
        if synth is None:
            info = _(
                "Select 'Dual Voice (64-bit + 32-bit SAPI 5)' as the speech "
                "synthesizer in NVDA's speech settings to configure it here."
            )
            label = wx.StaticText(self, label=info)
            label.Wrap(self.GetSize()[0])
            sizer.Add(label)
            return

        self._synth = synth
        self._voices = synth.getSecondaryVoices()  # [{"id","description",...}]
        self._voiceIds = [v["id"] for v in self._voices]
        voiceNames = [v["description"] for v in self._voices]

        # Secondary voice (32-bit) picker.
        # Translators: label for the 32-bit secondary voice dropdown.
        sizer.Add(wx.StaticText(self, label=_("Secondary (32-bit) &voice:")))
        self._voiceChoice = wx.Choice(self, choices=voiceNames)
        if synth.secondaryVoiceId in self._voiceIds:
            self._voiceChoice.SetSelection(self._voiceIds.index(synth.secondaryVoiceId))
        elif voiceNames:
            self._voiceChoice.SetSelection(0)
        self._voiceChoice.Bind(wx.EVT_CHOICE, self._onVoice)
        sizer.Add(self._voiceChoice)

        # Which script the secondary voice reads.
        self._isLatin = wx.CheckBox(
            self,
            # Translators: checkbox to use the secondary voice for Latin text.
            label=_("&Use the secondary voice for Latin text instead of non-Latin."),
        )
        self._isLatin.SetValue(synth._secondaryIsLatin)
        self._isLatin.Bind(wx.EVT_CHECKBOX, self._onIsLatin)
        sizer.Add(self._isLatin)

        # Secondary rate / pitch / volume.
        # Translators: label for the secondary voice rate slider.
        sizer.Add(wx.StaticText(self, label=_("&Rate:")))
        self._rate = self._slider(sizer, synth._secondaryRate, self._onRate)
        # Translators: label for the secondary voice pitch slider.
        sizer.Add(wx.StaticText(self, label=_("&Pitch:")))
        self._pitch = self._slider(sizer, synth._secondaryPitch, self._onPitch)
        # Translators: label for the secondary voice volume slider.
        sizer.Add(wx.StaticText(self, label=_("V&olume:")))
        self._volume = self._slider(sizer, synth._secondaryVolume, self._onVolume)

        # Segmentation options.
        self._priority = wx.CheckBox(
            self,
            # Translators: prioritise non-Latin text when classifying ambiguous characters.
            label=_("P&rioritize non-Latin text over Latin text."),
        )
        self._priority.SetValue(synth._nonLatinPriority)
        self._priority.Bind(wx.EVT_CHECKBOX, self._onPriority)
        sizer.Add(self._priority)

        self._context = wx.CheckBox(
            self,
            # Translators: read numbers/punctuation based on surrounding text.
            label=_("Read &numbers and punctuation based on surrounding text."),
        )
        self._context.SetValue(synth._considerContext)
        self._context.Bind(wx.EVT_CHECKBOX, self._onContext)
        sizer.Add(self._context)

    def _slider(self, sizer, value, handler):
        s = wx.Slider(self, value=value, minValue=0, maxValue=100, style=wx.SL_HORIZONTAL)
        s.Bind(wx.EVT_SLIDER, handler)
        sizer.Add(s)
        return s

    # --- change handlers --------------------------------------------------
    def _onVoice(self, event):
        idx = self._voiceChoice.GetSelection()
        if 0 <= idx < len(self._voiceIds):
            self._synth.secondaryVoiceId = self._voiceIds[idx]

    def _onIsLatin(self, event):
        self._synth._secondaryIsLatin = self._isLatin.GetValue()

    def _onRate(self, event):
        self._synth._secondaryRate = self._rate.GetValue()

    def _onPitch(self, event):
        self._synth._secondaryPitch = self._pitch.GetValue()

    def _onVolume(self, event):
        self._synth._secondaryVolume = self._volume.GetValue()

    def _onPriority(self, event):
        self._synth._nonLatinPriority = self._priority.GetValue()

    def _onContext(self, event):
        self._synth._considerContext = self._context.GetValue()

    # --- ok / cancel ------------------------------------------------------
    def onOk(self, event):
        synth = _mixed_synth()
        if synth is not None:
            synth.saveSecondarySettings()
        return super(DualVoiceMixedSettingsDialog, self).onOk(event)

    def onCancel(self, event):
        # Restore the live values from the saved config so a cancelled edit does
        # not persist. Requires the driver to expose a reload; here we simply
        # re-read the config section into the driver's attributes.
        synth = _mixed_synth()
        if synth is not None:
            import config

            c = config.conf["dual_voice_mixed"]
            synth.secondaryVoiceId = c["secondaryVoiceId"] or synth.secondaryVoiceId
            synth._secondaryRate = c["secondaryRate"]
            synth._secondaryPitch = c["secondaryPitch"]
            synth._secondaryVolume = c["secondaryVolume"]
            synth._secondaryIsLatin = c["secondaryIsLatin"]
            synth._nonLatinPriority = c["nonLatinPriority"]
            synth._considerContext = c["considerContext"]
        return super(DualVoiceMixedSettingsDialog, self).onCancel(event)
