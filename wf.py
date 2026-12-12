#!/usr/bin/env python3
"""Zero-install entry point: `python wf.py <command> ...`

Works from a plain checkout (or a copied folder on an isolated network) with
no pip install: it puts src/ on sys.path and hands over to the CLI.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from waveform_mcp.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
