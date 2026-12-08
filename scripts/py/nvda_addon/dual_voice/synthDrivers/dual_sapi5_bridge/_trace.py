# -*- coding: UTF-8 -*-
# A part of Dual Voice for NVDA - 32-bit SAPI 5 bridge.
# This file is covered by the GNU General Public License version 3.
#
# One switch for the driver's per-utterance progress logging.
#
# The render/dispatch lines are useful while bringing the audio path up, but
# they fire once (or more) for EVERY utterance, which buries the rest of the
# NVDA log. They are routed through trace() below and are off by default.
#
# To bring them back for a debugging session, either flip VERBOSE here, or from
# the NVDA Python console without editing the add-on:
#
#     from synthDrivers.dual_sapi5_bridge import _trace
#     _trace.VERBOSE = True
#
# trace() reads the module global at call time, so the change takes effect on
# the next utterance - no NVDA restart, no synth reload.

from logHandler import log

VERBOSE = False


def trace(message):
    """Log a per-utterance progress line, but only when VERBOSE is on."""
    if VERBOSE:
        log.debug(message)
