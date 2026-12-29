"""Compatibility import for console.firmware.deployment."""
import sys

from console.firmware import deployment as _implementation

sys.modules[__name__] = _implementation
