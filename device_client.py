"""Compatibility import for console.device.device_client."""
import sys

from console.device import device_client as _implementation

sys.modules[__name__] = _implementation
