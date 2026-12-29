"""Compatibility import for console.firmware.upgrade_flow."""
import sys

from console.firmware import upgrade_flow as _implementation

sys.modules[__name__] = _implementation
