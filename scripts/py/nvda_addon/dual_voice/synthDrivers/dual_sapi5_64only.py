# -*- coding: UTF-8 -*-
# A part of Dual Voice for NVDA - 64-bit-only variant.
# Copyright (C) 2026 Seyed Mahmood Taghavi-Shahri
# This file is covered by the GNU General Public License version 3.
#
# Same audio path as dual_sapi5_mixed - it renders the 64-bit primary voice to
# PCM at the fixed format, applies the SAME smoothing, and plays through its own
# WavePlayer - so it sounds identical to the mixed synth for everything the
# primary voice speaks. The difference: it NEVER launches the 32-bit helper
# process and needs no 32-bit voices, so it can load on the Windows secure /
# logon screen, where the mixed synth cannot (the secure desktop blocks the
# helper). All text is spoken by the single 64-bit primary voice; there is no
# 32-bit (e.g. IQ John / Chinese) voice in this variant, which is fine at a
# logon prompt where only the (Latin) password is typed.

import comtypes.client
import config
import nvwave

from logHandler import log
from speech.commands import (
    IndexCommand,
    CharacterModeCommand,
    BreakCommand,
    LangChangeCommand,
    PitchCommand,
    RateCommand,
    VolumeCommand,
    SpeechCommand,
)

from .dual_sapi5_mixed import (
    SynthDriver as _MixedSynthDriver,
    _SPSF_FOR_RATE,
    _CONF_SECTION,
    _CONFSPEC,
)
from .dual_sapi5_bridge import Orchestrator


class _NullBridge(object):
    """Stand-in for the 32-bit bridge. Supplies the audio format the orchestrator
    needs and no-op control methods. No process is ever spawned, and no secondary
    render is ever requested (the playlist has no secondary segments)."""

    audio_format = {"sampleRate": 22050, "bitsPerSample": 16, "channels": 1}

    def abort(self, run_id=0):
        pass

    def stop(self):
        pass


class SynthDriver(_MixedSynthDriver):
    name = "dual_sapi5_64only"
    description = "Dual Voice (64-bit only)"

    @classmethod
    def check(cls):
        # Needs only in-process 64-bit SAPI 5; no helper exe, so it is always
        # available (and, unlike the mixed synth, can start on secure screens).
        return True

    def __init__(self, _defaultVoiceToken=None):
        self._rate = 50
        self._pitch = 50
        self._volume = 100

        config.conf.spec[_CONF_SECTION] = _CONFSPEC

        self._primaryTts = comtypes.client.CreateObject("SAPI.SpVoice")
        if _defaultVoiceToken:
            self._primaryTts.Voice = _defaultVoiceToken

        # No helper process - a null bridge supplies the format only.
        self._bridge = _NullBridge()
        self._secondaryVoices = []

        fmt = self._bridge.audio_format
        self._player = nvwave.WavePlayer(
            channels=fmt["channels"],
            samplesPerSec=fmt["sampleRate"],
            bitsPerSample=fmt["bitsPerSample"],
            outputDevice=config.conf["audio"]["outputDevice"],
        )
        self._spsf = _SPSF_FOR_RATE.get(fmt["sampleRate"], 22)

        self._orch = Orchestrator(
            synth=self,
            player=self._player,
            bridge_client=self._bridge,
            primary_render=self._render_primary,
            primary_cleanup=self._release_primary_renderer,
        )

        c = config.conf[_CONF_SECTION]
        # Secondary settings are irrelevant here (single 64-bit voice); load the
        # attributes the inherited code paths reference so they exist.
        self._secondaryVoiceId = ""
        self._secondaryRate = c["secondaryRate"]
        self._secondaryPitch = c["secondaryPitch"]
        self._secondaryVolume = c["secondaryVolume"]
        self._secondaryIsLatin = False
        self._nonLatinPriority = False
        self._considerContext = False
        self._smoothSpikes = c["smoothSpikes"]

    def getSecondaryVoices(self):
        return []

    def _build_playlist(self, speechSequence):
        """Route ALL text to the 64-bit primary voice - there is no secondary
        voice in this variant. Prosody/character-mode handling matches the mixed
        driver so the audio is identical for the primary content."""
        playlist = []
        pitch_mult = 1.0
        rate_mult = 1.0
        volume_mult = 1.0
        spell = False

        def clamp_pct(v):
            return max(0, min(100, int(round(v))))

        for item in speechSequence:
            if isinstance(item, str):
                playlist.append(
                    {
                        "kind": "primary",
                        "text": item,
                        "pitch": clamp_pct(self._pitch * pitch_mult),
                        "rate": clamp_pct(self._rate * rate_mult),
                        "volume": clamp_pct(self._volume * volume_mult),
                        "spell": spell,
                    }
                )
            elif isinstance(item, IndexCommand):
                playlist.append({"kind": "index", "index": item.index})
            elif isinstance(item, BreakCommand):
                playlist.append({"kind": "break", "ms": item.time})
            elif isinstance(item, PitchCommand):
                pitch_mult = item.multiplier
            elif isinstance(item, RateCommand):
                rate_mult = item.multiplier
            elif isinstance(item, VolumeCommand):
                volume_mult = item.multiplier
            elif isinstance(item, CharacterModeCommand):
                spell = bool(item.state)
            elif isinstance(item, LangChangeCommand):
                # Expected, not unsupported: Dual Voice chooses the voice per
                # script from the text itself, so NVDA's language switches add
                # nothing here. Swallowed silently - it used to log a
                # debugWarning on every single utterance.
                pass
            elif isinstance(item, SpeechCommand):
                log.debugWarning("Unsupported speech command: %s" % item)
        return playlist
