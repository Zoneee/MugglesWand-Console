"""Compatibility import for console.ui.pages.training."""
import sys

from console.ui.pages import training as implementation

sys.modules[__name__] = implementation
