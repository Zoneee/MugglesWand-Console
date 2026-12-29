"""Compatibility import for console.diagnostics.runtime_log."""
import sys

from console.diagnostics import runtime_log as _implementation

sys.modules[__name__] = _implementation
