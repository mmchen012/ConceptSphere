# -*- coding: UTF-8 -*-
# A part of Dual Voice for NVDA - 32-bit SAPI 5 bridge.
# Copyright (C) 2026 Seyed Mahmood Taghavi-Shahri
# This file is covered by the GNU General Public License version 3.
#
# THE 32-BIT HELPER PROCESS.
# This module is meant to be frozen into a standalone 32-bit executable (see
# BUILD.md) and launched by client.py from inside 64-bit NVDA. It hosts a 32-bit
# SAPI 5 SpVoice, enumerates the 32-bit voices (the ones under
# HKLM\SOFTWARE\Wow6432Node\Microsoft\SPEECH\Voices that 64-bit NVDA cannot see),
# renders requested text runs to PCM at a FIXED common format, and streams the
# PCM back to NVDA over stdout using the shared framing in protocol.py.
#
# It does NOT play audio itself. NVDA owns the one and only audio device via its
# WavePlayer, so ordering, ducking and pause all stay correct. This mirrors the
# direction NV Access themselves are taking for 32-bit synth audio.
#
# Runs on a 32-bit Python (comtypes + pywin32-free; only ctypes + comtypes).

import sys
import os
import threading
import json
import queue

# When frozen, protocol.py is bundled alongside; when run from source during
# development, it is importable as a sibling.
try:
    from . import protocol
except Exception:  # pragma: no cover - frozen / script execution
    import protocol

from protocol import MsgType  # noqa: E402  (re-import name for brevity)

# The single fixed PCM format both engines emit, so NVDA can open one player.
# SPSF_22kHz16BitMono keeps the pipe cheap; bump to 48kHz if a voice sounds
# down-sampled. Must match the SpMemoryStream format constant used below and the
# WavePlayer parameters on the client side.
SAMPLE_RATE = 22050
BITS_PER_SAMPLE = 16
CHANNELS = 1
# comInterfaces / SpeechLib enum value for 22.05 kHz 16-bit mono.
SPSF_22kHz16BitMono = 22

_log_lock = threading.Lock()


def _log(message):
    """Human-readable logging on stderr (stdout is reserved for binary frames)."""
    with _log_lock:
        sys.stderr.write("[host32] %s\n" % message)
        sys.stderr.flush()


def _make_binary_stdio():
    """On Windows, force stdin/stdout into binary mode so PCM is not mangled by
    newline translation. Returns (stdin_buffer, stdout_buffer)."""
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    # Use the underlying binary buffers.
    stdin = getattr(sys.stdin, "buffer", sys.stdin)
    stdout = getattr(sys.stdout, "buffer", sys.stdout)
    return stdin, stdout


class SapiRenderer(object):
    """Wraps a 32-bit SAPI SpVoice and renders text runs to PCM in memory."""

    def __init__(self):
        import comtypes.client

        self._comtypes = comtypes.client
        self.tts = comtypes.client.CreateObject("SAPI.SpVoice")
        self._voiceTokens = self._enumerateTokens()

    def _enumerateTokens(self):
        tokens = self.tts.GetVoices()
        return [tokens[i] for i in range(len(tokens))]

    def list_voices(self):
        out = []
        for tok in self._voiceTokens:
            try:
                vid = tok.Id
                desc = tok.GetDescription()
                try:
                    name = tok.GetAttribute("name")
                except Exception:
                    name = desc
                try:
                    language = tok.GetAttribute("language")
                except Exception:
                    language = None
            except Exception as e:
                _log("skipping a voice: %s" % e)
                continue
            out.append({"id": vid, "description": desc, "name": name, "language": language})
        return out

    def _select_voice(self, voice_id):
        for tok in self._voiceTokens:
            if tok.Id == voice_id:
                self.tts.Voice = tok
                return True
        return False

    def render(self, xml, voice_id):
        """Render pre-built SAPI ``xml`` to raw PCM at the fixed format.

        Rate/pitch/volume are already expressed as absolute tags inside ``xml``
        (built on the NVDA side by the shared markup helper), so this side just
        selects the voice and speaks. Returns a ``bytes`` object of PCM samples.
        """
        comtypes = self._comtypes

        if voice_id:
            self._select_voice(voice_id)

        # SpVoice -> in-memory stream at the fixed format.
        stream = comtypes.CreateObject("SAPI.SpMemoryStream")
        stream.Format.Type = SPSF_22kHz16BitMono
        self.tts.AudioOutputStream = stream

        # Neutral baseline so the absolute tags in the XML are honoured cleanly.
        self.tts.Rate = 0
        self.tts.Volume = 100

        SVSFIsXML = 8  # SpeechVoiceSpeakFlags.IsXML (synchronous render)
        self.tts.Speak(xml, SVSFIsXML)

        data = stream.GetData()  # returns an array of bytes (VARIANT)
        return bytes(bytearray(data))


class Host(object):
    def __init__(self):
        self.stdin, self.stdout = _make_binary_stdio()
        self._write_lock = threading.Lock()
        self._renderer = None
        self._render_q = queue.Queue()
        self._aborted = set()
        self._abort_all = False
        self._stop = False
        self._voices = []            # cached voice dicts (filled by the worker)
        self._ready = threading.Event()
        self._init_error = None

    # --- framed writers (thread-safe) -------------------------------------
    def _send(self, msg_type, payload):
        with self._write_lock:
            protocol.write_frame(self.stdout, msg_type, payload)

    def _send_json(self, msg_type, obj):
        self._send(msg_type, json.dumps(obj).encode("utf-8"))

    def _send_audio(self, run_id, pcm):
        self._send(MsgType.AUDIO, protocol.pack_audio(run_id, pcm))

    # --- main loop --------------------------------------------------------
    def run(self):
        # All COM/SAPI work happens on the worker thread, which initializes COM
        # itself. The main thread only reads commands and writes frames.
        worker = threading.Thread(target=self._render_worker, name="host32-render")
        worker.daemon = True
        worker.start()

        # Wait for the worker to bring up SAPI (or fail).
        if not self._ready.wait(30):
            self._send_json(MsgType.ERROR, {"runId": None, "message": "SAPI init timed out"})
            return
        if self._init_error:
            self._send_json(MsgType.ERROR, {"runId": None, "message": self._init_error})
            return

        self._send_json(
            MsgType.READY,
            {
                "version": protocol.PROTOCOL_VERSION,
                "format": {
                    "sampleRate": SAMPLE_RATE,
                    "bitsPerSample": BITS_PER_SAMPLE,
                    "channels": CHANNELS,
                },
            },
        )

        while not self._stop:
            frame = protocol.read_frame(self.stdin)
            if frame is None:
                break  # NVDA closed the pipe
            msg_type, payload = frame
            try:
                self._handle(msg_type, payload)
            except Exception as e:
                _log("error handling %s: %s" % (msg_type, e))
                self._send_json(MsgType.ERROR, {"runId": None, "message": str(e)})
        self._stop = True
        self._render_q.put(None)

    def _handle(self, msg_type, payload):
        if msg_type == MsgType.HELLO:
            pass  # READY already sent after init
        elif msg_type == MsgType.LIST_VOICES:
            # Return the list cached by the worker; do NOT touch COM here (the
            # SpVoice lives on the worker thread's apartment).
            self._send_json(MsgType.VOICES, {"voices": self._voices})
        elif msg_type == MsgType.RENDER:
            req = json.loads(payload.decode("utf-8"))
            self._abort_all = False
            self._aborted.discard(req["runId"])
            self._render_q.put(req)
        elif msg_type == MsgType.ABORT:
            req = json.loads(payload.decode("utf-8"))
            run_id = req.get("runId", 0)
            if run_id == 0:
                self._abort_all = True
                # drain the queue
                try:
                    while True:
                        self._render_q.get_nowait()
                except queue.Empty:
                    pass
            else:
                self._aborted.add(run_id)
        elif msg_type == MsgType.SHUTDOWN:
            self._stop = True
            self._render_q.put(None)

    def _render_worker(self):
        # This is the ONLY thread that touches COM. Initialize COM here, create
        # the SAPI voice here, and render here, so the apartment is consistent.
        import comtypes

        try:
            try:
                # STA matches the init that already worked for voice creation and
                # enumeration; synchronous Speak pumps internally so no message
                # loop is needed. Create the voice and render on THIS thread.
                comtypes.CoInitialize()
            except OSError:
                pass
            self._renderer = SapiRenderer()
            self._voices = self._renderer.list_voices()
        except Exception as e:
            self._init_error = "SAPI init failed: %s" % e
            _log(self._init_error)
            self._ready.set()
            return
        self._ready.set()

        while True:
            req = self._render_q.get()
            if req is None or self._stop:
                break
            run_id = req["runId"]
            if self._abort_all or run_id in self._aborted:
                continue
            try:
                pcm = self._renderer.render(
                    xml=req["xml"],
                    voice_id=req.get("voiceId", ""),
                )
            except Exception as e:
                self._send_json(MsgType.ERROR, {"runId": run_id, "message": str(e)})
                continue
            if self._abort_all or run_id in self._aborted:
                continue
            # Chunk PCM so NVDA can start playing before the whole run is done.
            CHUNK = 16384
            for i in range(0, len(pcm), CHUNK):
                if self._abort_all or run_id in self._aborted:
                    break
                self._send_audio(run_id, pcm[i : i + CHUNK])
            self._send_json(MsgType.AUDIO_END, {"runId": run_id})

        try:
            comtypes.CoUninitialize()
        except Exception:
            pass


def main():
    Host().run()


if __name__ == "__main__":
    main()
