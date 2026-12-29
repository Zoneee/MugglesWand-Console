"""Compatibility entry for :mod:`console.training.workflow`."""
import sys

from console.training import workflow as _implementation

sys.modules[__name__] = _implementation
