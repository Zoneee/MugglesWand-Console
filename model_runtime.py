"""Compatibility entry for :mod:`console.inference.model_runtime`."""
import sys

from console.inference import model_runtime as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())
else:
    sys.modules[__name__] = _implementation
