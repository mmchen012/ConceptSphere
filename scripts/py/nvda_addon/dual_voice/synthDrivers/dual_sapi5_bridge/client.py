# -*- coding: UTF-8 -*-
# A part of Dual Voice for NVDA - 32-bit SAPI 5 bridge.
# Copyright (C) 2026 Seyed Mahmood Taghavi-Shahri
# This file is covered by the GNU General Public License version 3.
#
# THE CLIENT. Runs inside 64-bit NVDA. Spawns and owns the 32-bit helper .exe,
# speaks the protocol from protocol.py, exposes:
#   * list_voices()  -> the 32-bit voices for the settings dialog,
#   * render(runId, voiceId, xml, on_pcm, on_end, on_error)
#     -> asynchronously pulls PCM back and calls on_pcm(runId, bytes) in arrival
#        order, then on_end(runId).
# The orchestrator (orchestrator.py) turns those callbacks into ordered feeds
# into a single nvwave.WavePlayer.
#
# The helper is tied to a Windows Job Object so it is force-killed if NVDA exits
# unexpectedly (best-effort; degrades gracefully if the Job APIs are unavailable).

import os
import sys
import json
import threading
import subprocess

from logHandler import log

from . import protocol
from .protocol import MsgType


class BridgeError(Exception):
    pass


class Sapi32BridgeClient(object):
    def __init__(self, helper_exe_path):
        self._exe = helper_exe_path
        self._proc = None
        self._reader = None
        self._write_lock = threading.Lock()
        self._ready = threading.Event()
        self._format = None  # {"sampleRate","bitsPerSample","channels"}
        self._voices = []
        self._voices_event = threading.Event()
        # Per-run callbacks: runId -> {"pcm":fn, "end":fn, "error":fn}
        self._runs = {}
        self._runs_lock = threading.Lock()
        self._job = None

    # --- lifecycle --------------------------------------------------------
    def start(self, timeout=10.0):
        if not os.path.isfile(self._exe):
            raise BridgeError("32-bit helper not found: %s" % self._exe)
        creationflags = 0
        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW  # hide console
            creationflags = 0x08000000  # CREATE_NO_WINDOW
        self._proc = subprocess.Popen(
            [self._exe],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            creationflags=creationflags,
            startupinfo=startupinfo,
        )
        self._assign_to_job()
        self._reader = threading.Thread(target=self._read_loop, name="sapi32-bridge-reader")
        self._reader.daemon = True
        self._reader.start()
        self._stderr_thread = threading.Thread(target=self._drain_stderr, name="sapi32-bridge-stderr")
        self._stderr_thread.daemon = True
        self._stderr_thread.start()
        self._send_json(MsgType.HELLO, {"version": protocol.PROTOCOL_VERSION})
        if not self._ready.wait(timeout):
            self.stop()
            raise BridgeError("32-bit helper did not become ready within %ss" % timeout)

    def stop(self):
        try:
            if self._proc and self._proc.poll() is None:
                try:
                    self._send_json(MsgType.SHUTDOWN, {})
                except Exception:
                    pass
                try:
                    self._proc.wait(timeout=2.0)
                except Exception:
                    self._proc.kill()
        finally:
            self._close_job()
            self._proc = None

    def is_alive(self):
        return bool(self._proc and self._proc.poll() is None)

    # --- public API -------------------------------------------------------
    @property
    def audio_format(self):
        return self._format

    def list_voices(self, timeout=5.0):
        self._voices_event.clear()
        self._send_json(MsgType.LIST_VOICES, {})
        if not self._voices_event.wait(timeout):
            log.warning("dual_voice: timed out listing 32-bit voices")
        return list(self._voices)

    def render(self, run_id, voice_id, xml, on_pcm, on_end, on_error=None):
        """Ask the helper to render pre-built SAPI ``xml`` with voice ``voice_id``.
        PCM chunks arrive via on_pcm(runId, bytes) in order, then on_end(runId)."""
        with self._runs_lock:
            self._runs[run_id] = {"pcm": on_pcm, "end": on_end, "error": on_error}
        self._send_json(
            MsgType.RENDER,
            {"runId": run_id, "voiceId": voice_id, "xml": xml},
        )

    def abort(self, run_id=0):
        self._send_json(MsgType.ABORT, {"runId": run_id})
        if run_id == 0:
            with self._runs_lock:
                self._runs.clear()

    # --- protocol I/O -----------------------------------------------------
    def _send(self, msg_type, payload):
        if not self._proc:
            raise BridgeError("helper not running")
        with self._write_lock:
            protocol.write_frame(self._proc.stdin, msg_type, payload)

    def _send_json(self, msg_type, obj):
        self._send(msg_type, json.dumps(obj).encode("utf-8"))

    def _read_loop(self):
        stdout = self._proc.stdout
        while True:
            frame = protocol.read_frame(stdout)
            if frame is None:
                break
            msg_type, payload = frame
            try:
                self._dispatch(msg_type, payload)
            except Exception:
                log.error("dual_voice: error dispatching bridge frame", exc_info=True)
        # Pipe closed: fail any outstanding runs.
        with self._runs_lock:
            runs = list(self._runs.items())
            self._runs.clear()
        for run_id, cbs in runs:
            if cbs.get("error"):
                cbs["error"](run_id, "helper stream closed")

    def _dispatch(self, msg_type, payload):
        if msg_type == MsgType.READY:
            obj = json.loads(payload.decode("utf-8"))
            self._format = obj.get("format")
            self._ready.set()
        elif msg_type == MsgType.VOICES:
            obj = json.loads(payload.decode("utf-8"))
            self._voices = obj.get("voices", [])
            self._voices_event.set()
        elif msg_type == MsgType.AUDIO:
            run_id, pcm = protocol.unpack_audio(payload)
            cb = self._run_cb(run_id, "pcm")
            if cb:
                cb(run_id, pcm)
        elif msg_type == MsgType.AUDIO_END:
            obj = json.loads(payload.decode("utf-8"))
            run_id = obj["runId"]
            cb = self._run_cb(run_id, "end")
            with self._runs_lock:
                self._runs.pop(run_id, None)
            if cb:
                cb(run_id)
        elif msg_type == MsgType.ERROR:
            obj = json.loads(payload.decode("utf-8"))
            run_id = obj.get("runId")
            log.warning("dual_voice bridge error (%s): %s" % (run_id, obj.get("message")))
            if run_id is not None:
                cb = self._run_cb(run_id, "error")
                with self._runs_lock:
                    self._runs.pop(run_id, None)
                if cb:
                    cb(run_id, obj.get("message"))
        elif msg_type == MsgType.LOG:
            obj = json.loads(payload.decode("utf-8"))
            log.debug("host32: %s" % obj.get("message"))

    def _run_cb(self, run_id, key):
        with self._runs_lock:
            entry = self._runs.get(run_id)
        return entry.get(key) if entry else None

    def _drain_stderr(self):
        for raw in iter(self._proc.stderr.readline, b""):
            try:
                log.debug("host32 stderr: %s" % raw.decode("utf-8", "replace").rstrip())
            except Exception:
                pass

    # --- Windows Job Object (best-effort child cleanup) -------------------
    def _assign_to_job(self):
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.windll.kernel32
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
            self._job = k32.CreateJobObjectW(None, None)
            if not self._job:
                return

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                    ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.POINTER(ctypes.c_ulong)),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(n, ctypes.c_ulonglong) for n in
                            ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                             "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            k32.SetInformationJobObject(self._job, 9, ctypes.byref(info), ctypes.sizeof(info))
            handle = int(self._proc._handle)
            k32.AssignProcessToJobObject(self._job, handle)
        except Exception:
            log.debugWarning("dual_voice: could not assign helper to a Job Object", exc_info=True)
            self._job = None

    def _close_job(self):
        if self._job and os.name == "nt":
            try:
                import ctypes

                ctypes.windll.kernel32.CloseHandle(self._job)
            except Exception:
                pass
        self._job = None
