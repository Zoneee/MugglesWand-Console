"""Compatibility import for console.device.discovery_dialog."""
import sys

from console.device import discovery_dialog as _implementation

sys.modules[__name__] = _implementation
