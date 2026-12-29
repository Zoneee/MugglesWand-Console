"""Compatibility import for console.storage.io."""
import sys

from console.storage import io as implementation

sys.modules[__name__] = implementation
