"""Compatibility import for console.ui.pages.control_center."""
import sys

from console.ui.pages import control_center as implementation

sys.modules[__name__] = implementation
