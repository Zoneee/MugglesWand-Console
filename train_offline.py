"""Compatibility entry for :mod:`console.training.train_offline`."""
import sys

from console.training import train_offline as _implementation

if __name__ == "__main__":
    _implementation.main()
else:
    sys.modules[__name__] = _implementation
