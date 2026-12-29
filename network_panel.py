"""Compatibility import for console.diagnostics.network_panel."""
import sys

from console.diagnostics import network_panel as _implementation

sys.modules[__name__] = _implementation
