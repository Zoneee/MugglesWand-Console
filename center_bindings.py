"""Compatibility import for console.bindings.center_bindings."""
import sys

from console.bindings import center_bindings as _implementation

sys.modules[__name__] = _implementation
