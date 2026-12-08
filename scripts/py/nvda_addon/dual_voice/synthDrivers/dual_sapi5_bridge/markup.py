# -*- coding: UTF-8 -*-
# A part of Dual Voice for NVDA - 32-bit SAPI 5 bridge.
# Copyright (C) 2026 Seyed Mahmood Taghavi-Shahri
# This file is covered by the GNU General Public License version 3.
#
# One place that turns a text run + NVDA-style rate/pitch/volume percentages
# into SAPI 5 XML. Used for BOTH the 64-bit primary voice and the 32-bit
# secondary voice so they honour rate/pitch/volume (and per-command multipliers)
# identically - the parity requirement.

# NVDA percent (0..100) -> SAPI absolute tag values, matching the built-in driver.
def pct_to_pitch(percent):
    # SAPI <pitch absmiddle> range is roughly -10..10.
    return _clamp(percent // 2 - 25, -10, 10)


def pct_to_rate(percent):
    # SAPI <rate absspeed> range is -10..10.
    return _clamp((percent - 50) // 5, -10, 10)


def pct_to_volume(percent):
    # SAPI <volume level> range is 0..100.
    return _clamp(int(percent), 0, 100)


def _clamp(value, lo, hi):
    return max(lo, min(hi, value))


def escape(text):
    """Escape content so real '<' in the text is not treated as markup."""
    return text.replace("<", "&lt;")


def wrap_run(text, pitch_pct, rate_pct, volume_pct, spell=False):
    """Return SAPI XML for one run.

    ``text`` is raw content (escaped here). pitch/rate/volume are NVDA percents
    (0..100). All three tags are always emitted so playback is deterministic
    regardless of the voice's own defaults.
    """
    inner = escape(text)
    if spell:
        inner = "<spell>%s</spell>" % inner
    return (
        '<pitch absmiddle="%d">'
        '<rate absspeed="%d">'
        '<volume level="%d">'
        "%s"
        "</volume></rate></pitch>"
    ) % (pct_to_pitch(pitch_pct), pct_to_rate(rate_pct), pct_to_volume(volume_pct), inner)
