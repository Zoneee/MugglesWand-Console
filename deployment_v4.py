"""Compatibility import for console.firmware.deployment_v4."""
import sys

from console.firmware import deployment_v4 as _implementation

sys.modules[__name__] = _implementation
