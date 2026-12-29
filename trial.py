"""Compatibility entry for :mod:`console.inference.trial`."""
import sys

from console.inference import trial as _implementation

sys.modules[__name__] = _implementation
