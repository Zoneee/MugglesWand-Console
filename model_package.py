"""Compatibility entry for :mod:`console.models.model_package`."""
import sys

from console.models import model_package as _implementation

sys.modules[__name__] = _implementation
