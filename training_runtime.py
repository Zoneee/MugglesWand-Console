"""Compatibility entry for :mod:`console.training.training_runtime`."""
import sys

from console.training import training_runtime as _implementation

sys.modules[__name__] = _implementation
