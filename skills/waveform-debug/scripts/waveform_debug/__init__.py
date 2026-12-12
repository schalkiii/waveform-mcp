"""waveform_debug - read, analyze and debug digital simulation waveforms.

The package is the engine behind the `wf.py` CLI that ships in this skill. It
parses VCD with the standard library and FSDB through Verdi NPI, then answers
questions about a dump: values at a time, edges, handshakes, X intervals, state
sequences, clock stats, protocol rules, and differences between two dumps.
"""

__version__ = "3.0.0"
__all__ = ["WaveformSession", "coerce_time_to_ps", "classify_edge"]

from .core import WaveformSession, coerce_time_to_ps, classify_edge
