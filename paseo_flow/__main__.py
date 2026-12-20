"""Module entry point for ``python -m paseo_flow``."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
