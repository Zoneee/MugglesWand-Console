"""Compatibility entry for :mod:`console.models.model_install`."""
import sys

from console.models import model_install as _implementation

sys.modules[__name__] = _implementation
