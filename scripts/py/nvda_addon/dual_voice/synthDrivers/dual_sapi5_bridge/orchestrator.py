# -*- coding: UTF-8 -*-
# A part of Dual Voice for NVDA - 32-bit SAPI 5 bridge.
# Copyright (C) 2026 Seyed Mahmood Taghavi-Shahri
# This file is covered by the GNU General Public License version 3.
#
# THE AUDIO-SEQUENCING CORE.
# Turns one playlist into ordered PCM fed to a SINGLE nvwave.WavePlayer, so the
# 64-bit primary voice and the 32-bit secondary voice play in the right order in
# one utterance, and index/done events fire at the correct audio positions.
#
# Segments are dicts:
#   {"kind":"primary",   "text","pitch","rate","volume","spell"}
#   {"kind":"secondary", "text","pitch","rate","volume","spell"}  (+ "runId" added here)
#   {"kind":"index",     "index"}
#   {"kind":"break",     "ms"}
#
# rate/pitch/volume are NVDA percents (0..100) already carrying any per-command
# multipliers, computed by the driver's playlist builder. The orchestrator turns
# each speech segment into SAPI XML via the shared markup module - the SAME path
# for both engines - so both honour rate/pitch/volume identically.

from collections import deque
import os
import queueHandler
import threading

from logHandler import log
from synthDriverHandler import synthIndexReached, synthDoneSpeaking

from . import markup, _trace


class _SecondaryBuffer(object):
    """Collects PCM chunks for one secondary run and signals completion."""

    def __init__(self):
        self.chunks = []
        self.done = threading.Event()
        self.failed = False


class Orchestrator(object):
    def __init__(self, synth, player, bridge_client, primary_render, primary_cleanup=None):
        self._synth = synth
        self._player = player
        self._bridge = bridge_client
        self._primary_render = primary_render
        self._primary_cleanup = primary_cleanup
        self._state = threading.Condition(threading.RLock())
        self._pending = deque()
        self._cancel = threading.Event()
        self._closed = False
        self._submission = 0
        self._worker = None
        self._run_seq = 0
        self._secondary = {}
        self._sec_lock = threading.Lock()
        self._format = self._bridge.audio_format or {
            "sampleRate": 22050, "bitsPerSample": 16, "channels": 1,
        }
        log.info("Dual Voice ordered speech queue revision=1 active for %s", getattr(synth, "name", "unknown"))

    def speak(self, playlist, secondary_voice_id):
        """Append a snapshot; never stop audio merely because more text arrived."""
        prepared = []
        for original in playlist:
            seg = dict(original)
            if seg["kind"] in ("primary", "secondary"):
                seg["xml"] = markup.wrap_run(
                    seg["text"], seg["pitch"], seg["rate"], seg["volume"],
                    seg.get("spell", False),
                )
            prepared.append(seg)
        with self._state:
            if self._closed:
                return
            self._submission += 1
            self._pending.append((self._cancel, prepared, secondary_voice_id))
            if self._worker is None:
                self._worker = threading.Thread(target=self._work, name="dual-voice-feeder", daemon=True)
                self._worker.start()
            self._state.notify()

    def cancel(self):
        """Stop promptly; a synchronous SAPI render may finish later in isolation."""
        with self._state:
            self._cancel.set()
            self._cancel = threading.Event()
            self._pending.clear()
            try:
                self._player.stop()
            except Exception:
                log.debugWarning("dual_voice: player stop failed", exc_info=True)
            try:
                self._bridge.abort(0)
            except Exception:
                log.debugWarning("dual_voice: helper abort failed", exc_info=True)
            with self._sec_lock:
                for buf in self._secondary.values():
                    buf.failed = True
                    buf.done.set()
                self._secondary.clear()
            self._state.notify()

    def terminate(self):
        with self._state:
            self._closed = True
            self.cancel()
            worker = self._worker
        # The feeder closes its own player and releases its own COM objects.
        # Never close a WavePlayer while an old render can still feed it.
        if worker is None:
            self._player.close()
        elif worker is not threading.current_thread():
            worker.join(timeout=1.0)

    def pause(self, switch):
        self._player.pause(switch)

    def _work(self):
        com = None
        try:
            if os.name == "nt":
                import comtypes
                comtypes.CoInitialize()
                com = comtypes
            while True:
                with self._state:
                    while not self._pending and not self._closed:
                        self._state.wait()
                    if self._closed:
                        return
                    epoch, playlist, voice_id = self._pending.popleft()
                try:
                    self._feed_playlist(epoch, playlist, voice_id)
                    if epoch.is_set():
                        continue
                    with self._state:
                        if self._pending:
                            continue
                        serial = self._submission
                    self._player.idle()
                    queueHandler.queueFunction(
                        queueHandler.eventQueue, self._notify_done, epoch, serial,
                    )
                except Exception:
                    log.error("dual_voice: feeder failed", exc_info=True)
                    with self._state:
                        if not epoch.is_set():
                            self.cancel()
        finally:
            try:
                if self._primary_cleanup:
                    self._primary_cleanup()
                self._player.close()
            finally:
                if com is not None:
                    com.CoUninitialize()

    def _feed_playlist(self, epoch, playlist, secondary_voice_id):
        for seg in playlist:
            if epoch.is_set():
                return
            kind = seg["kind"]
            if kind == "primary":
                pcm = self._render_primary(seg["xml"], seg.get("voiceId"))
                self._feed(epoch, pcm)
            elif kind == "secondary":
                self._feed(epoch, self._render_secondary(epoch, seg, secondary_voice_id))
            elif kind == "break":
                self._feed(epoch, self._silence(seg["ms"]))
            elif kind == "index":
                # Silent runs must still acknowledge their index, after all
                # earlier audio drains. A zero-byte feed callback is unnecessary.
                self._player.sync()
                queueHandler.queueFunction(
                    queueHandler.eventQueue, self._notify_index, epoch, seg["index"],
                )

    def _notify_index(self, epoch, index):
        with self._state:
            if not epoch.is_set() and not self._closed:
                synthIndexReached.notify(synth=self._synth, index=index)

    def _notify_done(self, epoch, serial):
        with self._state:
            if not epoch.is_set() and not self._closed and serial == self._submission:
                synthDoneSpeaking.notify(synth=self._synth)

    def _render_primary(self, xml, voice_id):
        try:
            return self._primary_render(xml, voice_id)
        except Exception:
            log.error("dual_voice: primary render failed", exc_info=True)
            return b""

    def _render_secondary(self, epoch, seg, voice_id):
        # Dispatch only from the feeder so cancellation cannot race a new
        # playlist's helper requests. The helper executable stays unchanged.
        with self._state:
            if epoch.is_set():
                return b""
            self._run_seq += 1
            run_id = self._run_seq
            buf = _SecondaryBuffer()
            with self._sec_lock:
                self._secondary[run_id] = buf
            try:
                self._bridge.render(
                    run_id=run_id, voice_id=voice_id, xml=seg["xml"],
                    on_pcm=self._on_secondary_pcm, on_end=self._on_secondary_end,
                    on_error=self._on_secondary_error,
                )
            except Exception:
                with self._sec_lock:
                    self._secondary.pop(run_id, None)
                log.error("dual_voice: secondary dispatch failed", exc_info=True)
                return b""
        while not buf.done.wait(0.1):
            if epoch.is_set():
                return b""
        with self._sec_lock:
            self._secondary.pop(run_id, None)
        if buf.failed or epoch.is_set():
            return b""
        return b"".join(buf.chunks)

    def _on_secondary_pcm(self, run_id, pcm):
        with self._sec_lock:
            buf = self._secondary.get(run_id)
            if buf is not None and not buf.done.is_set():
                buf.chunks.append(pcm)

    def _on_secondary_end(self, run_id):
        with self._sec_lock:
            buf = self._secondary.get(run_id)
            if buf is not None:
                buf.done.set()

    def _on_secondary_error(self, run_id, message):
        with self._sec_lock:
            buf = self._secondary.get(run_id)
            if buf is not None:
                buf.failed = True
                buf.done.set()
        log.warning("dual_voice: secondary run %d failed", run_id)

    def _feed(self, epoch, pcm):
        if pcm and not epoch.is_set():
            # feed() may block. cancel() must remain able to call stop().
            self._player.feed(pcm)
            if epoch.is_set():
                self._player.stop()

    def _silence(self, milliseconds):
        frames = self._format["sampleRate"] * max(0, int(milliseconds)) // 1000
        frame_bytes = (self._format["bitsPerSample"] // 8) * self._format["channels"]
        return b"\x00" * (frames * frame_bytes)
