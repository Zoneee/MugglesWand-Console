"""Compatibility entry for :mod:`console.capture.preprocessing_v3`."""
import sys

from console.capture import preprocessing_v3 as _implementation

sys.modules[__name__] = _implementation
