# -*- coding: UTF-8 -*-
# A part of Dual Voice for NVDA - 32-bit SAPI 5 bridge.
# Copyright (C) 2026 Seyed Mahmood Taghavi-Shahri
# This file is covered by the GNU General Public License version 3.
#
# Shared wire protocol used by BOTH sides of the bridge:
#   * the client, which runs inside 64-bit NVDA (client.py), and
#   * the host, which runs inside the 32-bit helper process (host32.py, frozen
#     to a 32-bit .exe).
# Keeping the framing in one module guarantees the two ends stay in sync.
#
# Transport: the client spawns the helper and talks to it over the helper's
# stdin (client -> host) and stdout (host -> client). stdout MUST be pure binary
# (see host32._make_binary_stdio); all human-readable logging goes on stderr.
#
# Frame layout (little-endian):
#     byte 0      : message type   (uint8, see MsgType)
#     bytes 1..4  : payload length  (uint32)
#     bytes 5..   : payload         (length bytes)
# Text payloads are UTF-8 JSON. Audio payloads are: uint32 runId + raw PCM.

import struct
from enum import IntEnum

_HEADER = struct.Struct("<BI")  # msgType, payloadLen
_RUNID = struct.Struct("<I")

PROTOCOL_VERSION = 1


class MsgType(IntEnum):
    # client -> host
    HELLO = 1          # payload: {"version": int}
    LIST_VOICES = 2    # payload: {}
    RENDER = 3         # payload: {"runId", "voiceId", "xml"}  (xml == full SAPI XML)
    ABORT = 4          # payload: {"runId": int}  (0 == abort all)
    SHUTDOWN = 5       # payload: {}

    # host -> client
    READY = 20         # payload: {"version", "format": {...}}  format == the fixed PCM format
    VOICES = 21        # payload: {"voices": [{"id","description","name","language"}, ...]}
    AUDIO = 22         # payload: uint32 runId + PCM bytes (one chunk)
    AUDIO_END = 23     # payload: {"runId": int}
    ERROR = 24         # payload: {"runId": int|null, "message": str}
    LOG = 25           # payload: {"message": str}


def write_frame(stream, msg_type, payload):
    """Write one framed message. ``payload`` is raw bytes."""
    stream.write(_HEADER.pack(int(msg_type), len(payload)))
    if payload:
        stream.write(payload)
    stream.flush()


def read_frame(stream):
    """Read one framed message. Returns (MsgType, payload_bytes) or None on EOF."""
    header = _read_exactly(stream, _HEADER.size)
    if header is None:
        return None
    msg_type, length = _HEADER.unpack(header)
    payload = _read_exactly(stream, length) if length else b""
    if payload is None:
        return None
    return MsgType(msg_type), payload


def _read_exactly(stream, n):
    """Read exactly ``n`` bytes; return None if the stream closes early."""
    chunks = []
    remaining = n
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


# --- audio-payload helpers -------------------------------------------------

def pack_audio(run_id, pcm_bytes):
    return _RUNID.pack(run_id) + pcm_bytes


def unpack_audio(payload):
    run_id = _RUNID.unpack_from(payload, 0)[0]
    return run_id, payload[_RUNID.size:]
