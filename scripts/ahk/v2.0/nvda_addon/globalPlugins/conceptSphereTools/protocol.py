"""MiniTray's existing controller-client protocol, without NVDA dependencies.

Wire formats come from MiniTray.ahk and windows_ui_enhancements.py. Text fields
are split only after the fixed integer fields, preserving colons in titles.
Unknown or malformed private packets remain private and must never be spoken.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Packet:
    command: str
    numbers: tuple = ()
    text: str = ""
    valid: bool = True


FORMATS = {
    "QUIET": (1, False),
    "QUIETSAFE": (1, False),
    "NAV": (0, False),
    "FINAL": (0, True),
    "MENU": (1, True),
    "CLOSEMENU": (1, True),
    "CLOSETRAY": (2, True),
    "HIDEFINAL": (1, True),
    "HIDEFOCUS": (3, True),
    "RESTOREFINAL": (3, True),
    "FINALFOCUS": (2, True),
    "REPORTLINE": (2, False),
    "SAVEFOCUS": (2, False),
    "RESTORESAVEDFOCUS": (2, False),
    "MODEGUARD": (2, False),
    "NATIVERESTORE": (2, True),
}


def parse_packet(text):
    """Return None for ordinary speech, or a valid/invalid private Packet."""
    if not isinstance(text, str) or not text.startswith("\x01MT"):
        return None
    body = text[3:]
    # Both senders use the closing SOH. Reject truncated/multi-packet content
    # rather than accidentally speaking an untrusted trailing control string.
    if not body.endswith("\x01") or "\x01" in body[:-1]:
        return Packet("INVALID", valid=False)
    body = body[:-1]
    command, separator, payload = body.partition(":")
    if command not in FORMATS:
        return Packet(command, valid=False)
    count, has_text = FORMATS[command]
    if command == "NAV":
        return Packet(command, valid=not separator)
    if not separator:
        return Packet(command, valid=False)
    if count == 0:
        return Packet(command, text=payload)
    fields = payload.split(":", count if has_text else count - 1)
    if command == "NATIVERESTORE" and len(fields) == count:
        fields.append("")
    expected = count + int(has_text)
    if len(fields) != expected:
        return Packet(command, valid=False)
    try:
        numbers = tuple(int(value) for value in fields[:count])
        if any(value < 0 for value in numbers):
            raise ValueError("Negative protocol argument")
        if any(value > 0xFFFFFFFFFFFFFFFF for value in numbers):
            raise ValueError("Protocol argument exceeds pointer size")
    except (ValueError, TypeError):
        return Packet(command, valid=False)
    if command in {"QUIET", "QUIETSAFE", "MENU", "HIDEFINAL", "HIDEFOCUS", "RESTOREFINAL"}:
        numbers = (min(numbers[0], 1500),) + numbers[1:]
    if command == "MODEGUARD":
        numbers = (numbers[0], min(numbers[1], 5000))
    if command == "CLOSETRAY" and numbers[1] not in {0, 1}:
        return Packet(command, valid=False)
    return Packet(command, numbers, fields[-1] if has_text else "")
