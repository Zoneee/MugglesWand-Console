"""Compatibility import for console.storage.paths."""
import sys

from console.storage import paths as implementation

sys.modules[__name__] = implementation
