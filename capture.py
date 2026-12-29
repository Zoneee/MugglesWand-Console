"""Compatibility entry for :mod:`console.capture.capture`."""
import sys

from console.capture import capture as _implementation

sys.modules[__name__] = _implementation
