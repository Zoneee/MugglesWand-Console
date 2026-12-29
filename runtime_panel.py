"""Compatibility import for console.diagnostics.runtime_panel."""
import sys

from console.diagnostics import runtime_panel as _implementation

sys.modules[__name__] = _implementation
