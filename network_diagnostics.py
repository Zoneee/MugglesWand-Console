"""Compatibility import for console.diagnostics.network_diagnostics."""
import sys

from console.diagnostics import network_diagnostics as _implementation

sys.modules[__name__] = _implementation
