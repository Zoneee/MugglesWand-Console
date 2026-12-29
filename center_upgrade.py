"""Compatibility import for console.ui.pages.upgrade."""
import sys

from console.ui.pages import upgrade as implementation

sys.modules[__name__] = implementation
