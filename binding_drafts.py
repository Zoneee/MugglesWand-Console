"""Compatibility import for console.bindings.binding_drafts."""
import sys

from console.bindings import binding_drafts as _implementation

sys.modules[__name__] = _implementation
