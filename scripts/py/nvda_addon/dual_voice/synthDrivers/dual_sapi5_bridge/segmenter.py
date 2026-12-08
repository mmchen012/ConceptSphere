# -*- coding: UTF-8 -*-
# A part of Dual Voice for NVDA - 32-bit SAPI 5 bridge.
# Copyright (C) 2026 Seyed Mahmood Taghavi-Shahri
# This file is covered by the GNU General Public License version 3.
#
# Splits a text string into an ordered list of (is_secondary, subtext) runs,
# reusing the add-on's existing character classifier in synthDrivers._dualvoice
# so the Latin / non-Latin boundaries match exactly what the single-engine path
# produces. Unlike _dualvoice.nlp (which returns one XML string), this returns
# runs so the orchestrator can route each run to a different engine.

from synthDrivers import _dualvoice


def build_runs(text, latin_priority, consider_context, secondary_is_latin):
    """Return an ordered list of (is_secondary, subtext) tuples.

    ``secondary_is_latin`` decides which script the 32-bit secondary voice reads:
    if True the secondary voice reads Latin runs, otherwise it reads non-Latin
    runs (the usual case: 64-bit Latin primary + 32-bit non-Latin secondary).
    """
    runs = []
    if not text:
        return runs

    before_is_latin = bool(latin_priority)
    subtext = ""

    def flush(is_latin):
        nonlocal subtext
        if subtext:
            runs.append((_is_secondary(is_latin, secondary_is_latin), subtext))
            subtext = ""

    length = len(text)
    for i in range(length):
        letter = text[i]
        char_type = _dualvoice.charactertype(letter)
        if char_type == "complex":
            char_type = "space"
        elif char_type == "symbol":
            if consider_context:
                char_type = "Latin" if before_is_latin else "nonLatin"
            else:
                char_type = "Latin" if latin_priority else "nonLatin"
        if char_type == "space":
            subtext += letter
        elif char_type == "Latin":
            if before_is_latin:
                subtext += letter
            else:
                flush(is_latin=False)
                subtext = letter
                before_is_latin = True
        elif char_type == "nonLatin":
            if before_is_latin:
                flush(is_latin=True)
                subtext = letter
                before_is_latin = False
            else:
                subtext += letter
    flush(is_latin=before_is_latin)
    return runs


def _is_secondary(is_latin, secondary_is_latin):
    """A run is spoken by the secondary voice when its script matches the script
    assigned to the secondary voice."""
    return bool(is_latin) == bool(secondary_is_latin)
