# -*- coding: UTF-8 -*-
# A part of Dual Voice for NVDA - 32-bit SAPI 5 bridge.
# Copyright (C) 2026 Seyed Mahmood Taghavi-Shahri
# This file is covered by the GNU General Public License version 3.
#
# REFERENCE DRIVER for a true 64-bit-primary + 32-bit-secondary mix.
#   * 64-bit PRIMARY voice rendered IN-PROCESS to PCM (SpMemoryStream),
#   * 32-bit SECONDARY voice rendered by the helper via the bridge,
#   * both fed, in order, into ONE nvwave.WavePlayer by the Orchestrator.
#
# Now includes per-command rate/pitch/volume parity and the accessors the
# settings dialog (dialogs_mixed.py) needs to list 32-bit voices and store the
# chosen voice Id.
#
# Place at synthDrivers/dual_sapi5_mixed.py to expose it as a selectable synth.

import threading
import os
import locale
from collections import OrderedDict

import config
import nvwave
import comtypes.client
from comtypes import COMError
from logHandler import log
from synthDriverHandler import SynthDriver, VoiceInfo, synthIndexReached, synthDoneSpeaking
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

from .dual_sapi5_bridge import Sapi32BridgeClient, Orchestrator, segmenter, _trace

# SAPI SpMemoryStream format id matching the helper's fixed output.
# 22 == SPSF_22kHz16BitMono. Keep in step with host32.SAMPLE_RATE etc.
_SPSF_FOR_RATE = {22050: 22, 44100: 26, 48000: 39}

_CONF_SECTION = "dual_voice_mixed"
_CONFSPEC = {
    "secondaryVoiceId": "string(default='')",
    "secondaryRate": "integer(default=50)",
    "secondaryPitch": "integer(default=50)",
    "secondaryVolume": "integer(default=100)",
    "secondaryIsLatin": "boolean(default=False)",
    "nonLatinPriority": "boolean(default=False)",
    "considerContext": "boolean(default=False)",
    "smoothSpikes": "boolean(default=True)",
}


def _helper_exe_path():
    here = os.path.dirname(__file__)
    return os.path.join(here, "dual_sapi5_bridge", "bin", "dual_voice_host32.exe")


class SynthDriver(SynthDriver):
    name = "dual_sapi5_mixed"
    description = "Dual Voice (64-bit + 32-bit SAPI 5)"

    supportedSettings = (
        SynthDriver.VoiceSetting(),
        SynthDriver.RateSetting(),
        SynthDriver.PitchSetting(),
        SynthDriver.VolumeSetting(),
    )
    supportedCommands = {
        IndexCommand,
        CharacterModeCommand,
        BreakCommand,
        PitchCommand,
        RateCommand,
        VolumeCommand,
    }
    supportedNotifications = {synthIndexReached, synthDoneSpeaking}

    @classmethod
    def check(cls):
        return os.path.isfile(_helper_exe_path())

    def __init__(self, _defaultVoiceToken=None):
        self._rate = 50
        self._pitch = 50
        self._volume = 100

        config.conf.spec[_CONF_SECTION] = _CONFSPEC

        # Primary (64-bit) in-process voice, used for render-to-memory.
        self._primaryTts = comtypes.client.CreateObject("SAPI.SpVoice")
        if _defaultVoiceToken:
            self._primaryTts.Voice = _defaultVoiceToken

        # Bridge to the 32-bit helper.
        self._bridge = Sapi32BridgeClient(_helper_exe_path())
        self._bridge.start()
        self._secondaryVoices = self._bridge.list_voices()  # [{"id","description","name","language"}]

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

        # Load persisted secondary-voice settings.
        c = config.conf[_CONF_SECTION]
        self._secondaryVoiceId = c["secondaryVoiceId"] or (
            self._secondaryVoices[0]["id"] if self._secondaryVoices else ""
        )
        self._secondaryRate = c["secondaryRate"]
        self._secondaryPitch = c["secondaryPitch"]
        self._secondaryVolume = c["secondaryVolume"]
        self._secondaryIsLatin = c["secondaryIsLatin"]
        self._nonLatinPriority = c["nonLatinPriority"]
        self._considerContext = c["considerContext"]
        self._smoothSpikes = c["smoothSpikes"]

    def terminate(self):
        try:
            self._orch.terminate()
        finally:
            try:
                self._bridge.stop()
            except Exception:
                pass
            self._player = None

    # --- accessors used by the settings dialog ---------------------------
    def getSecondaryVoices(self):
        """List of {"id","description",...} for the 32-bit voices."""
        return list(self._secondaryVoices)

    def _get_secondaryVoiceId(self):
        return self._secondaryVoiceId

    def _set_secondaryVoiceId(self, value):
        self._secondaryVoiceId = value

    # Note: NVDA's SynthDriver (AutoPropertyObject) auto-creates the
    # `secondaryVoiceId` property from the _get_/_set_ methods above. Do NOT also
    # define it manually with property() - that raises a TypeError at class
    # creation and stops the whole driver from loading.

    # Simple attributes the dialog reads/writes directly:
    #   secondaryRate, secondaryPitch, secondaryVolume,
    #   secondaryIsLatin, nonLatinPriority, considerContext

    def saveSecondarySettings(self):
        c = config.conf[_CONF_SECTION]
        c["secondaryVoiceId"] = self._secondaryVoiceId
        c["secondaryRate"] = self._secondaryRate
        c["secondaryPitch"] = self._secondaryPitch
        c["secondaryVolume"] = self._secondaryVolume
        c["secondaryIsLatin"] = self._secondaryIsLatin
        c["nonLatinPriority"] = self._nonLatinPriority
        c["considerContext"] = self._considerContext

    # --- required SynthDriver bits ---------------------------------------
    def _getAvailableVoices(self):
        voices = OrderedDict()
        tokens = self._primaryTts.GetVoices()
        for i in range(len(tokens)):
            try:
                ID = tokens[i].Id
                name = tokens[i].GetDescription()
                try:
                    language = locale.windows_locale[
                        int(tokens[i].getattribute("language").split(";")[0], 16)
                    ]
                except KeyError:
                    language = None
            except COMError:
                continue
            voices[ID] = VoiceInfo(ID, name, language)
        return voices

    def _get_voice(self):
        return self._primaryTts.Voice.Id

    def _set_voice(self, value):
        tokens = self._primaryTts.GetVoices()
        for i in range(len(tokens)):
            if tokens[i].Id == value:
                self._primaryTts.Voice = tokens[i]
                return

    def _get_rate(self):
        return self._rate

    def _set_rate(self, value):
        self._rate = value

    def _get_pitch(self):
        return self._pitch

    def _set_pitch(self, value):
        self._pitch = value

    def _get_volume(self):
        return self._volume

    def _set_volume(self, value):
        self._volume = value

    # --- rendering & speaking --------------------------------------------
    def _render_primary(self, xml, voice_id):
        """Render the 64-bit primary voice to PCM at the common format. ``xml``
        is the full SAPI markup (built by the orchestrator via the shared markup
        helper), so we set a neutral baseline and just speak it."""
        # COM objects must be created and used in the same apartment. The
        # main-thread _primaryTts is only for settings/voice enumeration.
        local = getattr(self, "_render_local", None)
        if local is None:
            local = self._render_local = threading.local()
        tts = getattr(local, "tts", None)
        if tts is None:
            tts = local.tts = comtypes.client.CreateObject("SAPI.SpVoice")
        if voice_id and tts.Voice.Id != voice_id:
            tokens = tts.GetVoices()
            for i in range(len(tokens)):
                if tokens[i].Id == voice_id:
                    tts.Voice = tokens[i]
                    break
            else:
                raise RuntimeError("Selected primary voice is unavailable")
        stream = comtypes.client.CreateObject("SAPI.SpMemoryStream")
        # Assign a whole SpAudioFormat object. Mutating stream.Format.Type in
        # place is unreliable because the getter can return a disconnected copy,
        # leaving the stream at a default format that mismatches the player and
        # plays back as static/hiss.
        try:
            fmt = comtypes.client.CreateObject("SAPI.SpAudioFormat")
            fmt.Type = self._spsf
            stream.Format = fmt
        except Exception:
            stream.Format.Type = self._spsf  # fallback
        tts.AudioOutputStream = stream
        tts.Rate = 0
        tts.Volume = 100
        SVSFIsXML = 8
        tts.Speak(xml, SVSFIsXML)
        data = stream.GetData()
        pcm = bytes(bytearray(data))
        if len(pcm) % 2:  # keep 16-bit sample alignment
            pcm = pcm[:-1]
        raw = pcm
        if self._smoothSpikes:
            smoothed, spikes = self._smooth_pcm(pcm)
            if spikes:
                _trace.trace("DUALVOICE smoothed %d spike sample(s)" % spikes)
            pcm = smoothed
        self._maybe_dump(raw)  # dumps the RAW (pre-smoothing) render if capture is on
        _trace.trace("DUALVOICE primary render: %d bytes (spsf=%s)" % (len(pcm), self._spsf))
        return pcm

    def _smooth_pcm(self, pcm):
        """Detect and tame sharp transient spikes (clicks/pops) that some SAPI
        voices - notably Eloquence - emit on certain letters at certain rates,
        and de-click chunk edges. Operates on 16-bit mono PCM using only the
        stdlib (Python 3.13 removed audioop, and numpy is not guaranteed).

        Detection: a sample counts as a spike when it is BOTH very loud (near
        full scale) AND impulsive (jumps far from both neighbours) - that
        signature is a click, not normal speech, so normal audio is left alone.
        Returns (pcm_bytes, num_spikes_fixed)."""
        import array

        if len(pcm) < 8:
            return pcm, 0
        samples = array.array("h")
        samples.frombytes(pcm)
        n = len(samples)
        spikes = 0

        PEAK = 26000  # ~0.8 of full scale; normal speech rarely exceeds this
        JUMP = 14000  # sample-to-sample jump that marks an impulse
        # Only run the per-sample scan if a loud peak actually exists, so long
        # (say-all) renders that never clip stay fast.
        if max(samples) > PEAK or min(samples) < -PEAK:
            prev = samples[0]
            for i in range(1, n - 1):
                s = samples[i]
                nxt = samples[i + 1]
                if abs(s) > PEAK and abs(s - prev) > JUMP and abs(s - nxt) > JUMP:
                    samples[i] = (prev + nxt) // 2
                    spikes += 1
                    prev = samples[i]
                else:
                    prev = s

        sr = {22: 22050, 26: 44100, 39: 48000}.get(self._spsf, 22050)

        # Short fade-IN so the leading edge starts from zero (no onset click).
        fade_in = min(64, n // 4)  # ~3 ms
        for i in range(fade_in):
            g = i / fade_in
            samples[i] = int(samples[i] * g)

        # Trailing tail: some voices (Eloquence) leave a brief low-level noise /
        # breath after the final phoneme, heard as a tiny hiss at the end. Find
        # where real audio actually ends, allow a short natural decay, fade out,
        # and zero the trailing noise. GATE is low so soft fricatives (s, f) and
        # vowel decays are preserved.
        GATE = 500
        last = n - 1
        while last > 0 and abs(samples[last]) <= GATE:
            last -= 1
        tail = min(n - 1, last + int(0.006 * sr))   # ~6 ms natural decay allowed
        fade_out = min(int(0.012 * sr), tail)        # ~12 ms fade to zero
        for k in range(fade_out):
            g = 1.0 - (k / fade_out)
            idx = tail - fade_out + 1 + k
            if 0 <= idx < n:
                samples[idx] = int(samples[idx] * g)
        for i in range(tail + 1, n):
            samples[i] = 0

        return samples.tobytes(), spikes

    def _maybe_dump(self, pcm):
        """When capture is enabled, save the raw (pre-smoothing) render so it can
        be inspected. To enable, create an empty file named
        'dualvoice_capture.on' in the temp folder (%TEMP%). Delete it to stop."""
        import os
        import tempfile
        import time
        import wave

        flag = os.path.join(tempfile.gettempdir(), "dualvoice_capture.on")
        if not os.path.exists(flag):
            return
        rate = {22: 22050, 26: 44100, 39: 48000}.get(self._spsf, 22050)
        path = os.path.join(tempfile.gettempdir(), "dualvoice_render_%d.wav" % int(time.time() * 1000))
        try:
            with wave.open(path, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(pcm)
            log.info("DUALVOICE dumped raw render to %s" % path)
        except Exception:
            log.debugWarning("DUALVOICE could not dump render", exc_info=True)

    def speak(self, speechSequence):
        playlist = self._coalesce(self._build_playlist(speechSequence))
        voice_id = self._primaryTts.Voice.Id
        for seg in playlist:
            if seg["kind"] == "primary":
                seg["voiceId"] = voice_id
        self._orch.speak(playlist, self._secondaryVoiceId)

    def _coalesce(self, playlist):
        """Merge adjacent runs that go to the SAME voice with the SAME prosody
        into one render. Speaking them as separate SAPI utterances leaves a small
        pause (and extra render latency) between them - e.g. between a control's
        label and its role. Merging text the way the built-in driver concatenates
        a sequence removes that gap. Index/break items and voice switches break
        the chain, so ordering and bookmarks are preserved."""
        merged = []
        for seg in playlist:
            if (
                merged
                and seg["kind"] in ("primary", "secondary")
                and merged[-1]["kind"] == seg["kind"]
                and merged[-1]["pitch"] == seg["pitch"]
                and merged[-1]["rate"] == seg["rate"]
                and merged[-1]["volume"] == seg["volume"]
                and merged[-1].get("spell", False) == seg.get("spell", False)
            ):
                merged[-1]["text"] += seg["text"]
            else:
                merged.append(dict(seg))
        return merged

    def _build_playlist(self, speechSequence):
        """Flatten the NVDA sequence into ordered dict segments, folding the
        per-command pitch/rate/volume multipliers and character mode into each
        text run so both engines honour them (parity with the built-in driver)."""
        playlist = []
        pitch_mult = 1.0
        rate_mult = 1.0
        volume_mult = 1.0
        spell = False

        def clamp_pct(v):
            return max(0, min(100, int(round(v))))

        for item in speechSequence:
            if isinstance(item, str):
                runs = segmenter.build_runs(
                    item,
                    latin_priority=(not self._nonLatinPriority),
                    consider_context=self._considerContext,
                    secondary_is_latin=self._secondaryIsLatin,
                )
                for is_secondary, subtext in runs:
                    if is_secondary:
                        base_pitch, base_rate, base_vol = (
                            self._secondaryPitch,
                            self._secondaryRate,
                            self._secondaryVolume,
                        )
                    else:
                        base_pitch, base_rate, base_vol = self._pitch, self._rate, self._volume
                    playlist.append(
                        {
                            "kind": "secondary" if is_secondary else "primary",
                            "text": subtext,
                            "pitch": clamp_pct(base_pitch * pitch_mult),
                            "rate": clamp_pct(base_rate * rate_mult),
                            "volume": clamp_pct(base_vol * volume_mult),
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

    def cancel(self):
        self._orch.cancel()

    def pause(self, switch):
        self._orch.pause(switch)

    def _release_primary_renderer(self):
        """Release the feeder's SAPI objects before its COM apartment closes."""
        local = getattr(self, "_render_local", None)
        if local is not None and hasattr(local, "tts"):
            del local.tts
