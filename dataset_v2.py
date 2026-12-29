"""Compatibility entry for :mod:`console.storage.dataset_v2`."""
import sys

from console.storage import dataset_v2 as _implementation

sys.modules[__name__] = _implementation
