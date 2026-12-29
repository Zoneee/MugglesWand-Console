"""Compatibility entry for :mod:`console.storage.dataset_v3`."""
import sys

from console.storage import dataset_v3 as _implementation

sys.modules[__name__] = _implementation
