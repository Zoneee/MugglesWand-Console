"""Compatibility import for console.device.center_panels."""
import sys

from console.device import center_panels as _implementation

sys.modules[__name__] = _implementation
