"""Compatibility entry for :mod:`console.training.training_recipe`."""
import sys

from console.training import training_recipe as _implementation

sys.modules[__name__] = _implementation
