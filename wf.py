#!/usr/bin/env python3
"""Repository-root shim: same behaviour as skills/waveform-debug/scripts/wf.py.

Keeps `python wf.py <cmd>` working from the repo root while the real code lives
inside the skill directory, so the skill stays copy-and-run.
"""

import os
import runpy
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_SKILL_SCRIPTS = os.path.join(_HERE, "skills", "waveform-debug", "scripts")
sys.path.insert(0, _SKILL_SCRIPTS)
sys.argv[0] = os.path.join(_SKILL_SCRIPTS, "wf.py")

if __name__ == "__main__":
    runpy.run_path(sys.argv[0], run_name="__main__")
