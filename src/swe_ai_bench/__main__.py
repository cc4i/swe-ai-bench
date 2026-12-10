"""CLI entrypoint for `python3 -m swe_ai_bench`."""

import sys

from swe_ai_bench.cli import main

if __name__ == "__main__":
    sys.exit(main())
