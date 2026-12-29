"""Compatibility import for console.device.center_device."""
import sys

from console.device import center_device as _implementation

sys.modules[__name__] = _implementation
