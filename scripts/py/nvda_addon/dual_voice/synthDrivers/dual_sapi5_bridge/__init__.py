# -*- coding: UTF-8 -*-
# A part of Dual Voice for NVDA - 32-bit SAPI 5 bridge.
# Copyright (C) 2026 Seyed Mahmood Taghavi-Shahri
# This file is covered by the GNU General Public License version 3.
#
# Package glue. Import the client and orchestrator from here.

from .client import Sapi32BridgeClient, BridgeError
from .orchestrator import Orchestrator
from . import segmenter, protocol

__all__ = [
    "Sapi32BridgeClient",
    "BridgeError",
    "Orchestrator",
    "segmenter",
    "protocol",
]
