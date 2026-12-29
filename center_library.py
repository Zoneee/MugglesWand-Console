"""Compatibility import for console.ui.pages.library."""
import sys

from console.ui.pages import library as implementation

sys.modules[__name__] = implementation
