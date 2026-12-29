"""Compatibility import for console.ui.pages.training_tasks."""
import sys

from console.ui.pages import training_tasks as implementation

sys.modules[__name__] = implementation
