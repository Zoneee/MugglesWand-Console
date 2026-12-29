"""Compatibility entry for :mod:`console.capture.capture_v2`."""
import sys

from console.capture import capture_v2 as _implementation

sys.modules[__name__] = _implementation
