"""Compatibility import for console.device.wand_discovery."""
import sys

from console.device import wand_discovery as _implementation

sys.modules[__name__] = _implementation
