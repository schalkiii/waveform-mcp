#!/usr/bin/env python3
"""Skill entry point: python wf.py <command> <waveform> [flags]

Self-contained on purpose: the package sits next to this file, so copying the
skill directory to another machine (or into an isolated network) is enough.
Nothing to install, no server to keep running.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from waveform_debug.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
