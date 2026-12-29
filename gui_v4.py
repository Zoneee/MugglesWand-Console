"""Compatibility import for console.ui.pages.workspace."""
import sys

from console.ui.pages import workspace as implementation

sys.modules[__name__] = implementation
