"""Compatibility entry for :mod:`console.capture.preprocessing`."""
import sys

from console.capture import preprocessing as _implementation

sys.modules[__name__] = _implementation
