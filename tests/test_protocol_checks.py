#!/usr/bin/env python3
"""Protocol checks: prove they still catch real violations, and only those.

Background: the data_stability rule used to flag every WDATA change at the same
timestamp as WVALID rising (the beat's own data), and the response rule paired
the i-th B with the i-th WLAST, which invented violations on interleaved bursts.
Both produced tens of thousands of false "errors" on a real testbench dump.

These cases pin the behaviour down:
  clean       - legal stall, data stable         -> 0 violations
  data_change - data moves during a stall        -> exactly 1 data_stability
  beat_data   - data moves at the handshake edge -> 0 data_stability
  b_early     - B before any WLAST               -> exactly 1 bresp_before_wlast
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "skills", "waveform-debug", "scripts"))

from waveform_debug.core import WaveformSession  # noqa: E402

HEADER = """$date today $end
$timescale 1ns $end
$scope module tb $end
$var wire 1 ! wvalid $end
$var wire 1 ( wready $end
$var wire 32 ) wdata $end
$var wire 1 * wlast $end
$var wire 1 + bvalid $end
$var wire 1 , bready $end
$upscope $end
$enddefinitions $end
"""

# Identifier codes must avoid $ and # (VCD keywords / timestamp marker).
IDS = {"wvalid": "!", "wready": "(", "wdata": ")", "wlast": "*",
       "bvalid": "+", "bready": ","}


def header() -> str:
    return HEADER


def vec(value: int) -> str:
    """Value part only; make_vcd appends the identifier."""
    return "b" + format(value, "032b")


def make_vcd(events) -> str:
    """events: list of (time_ns, [(signal_name, value_string), ...])."""
    lines = [header()]
    for t, changes in events:
        lines.append("#%d" % t)
        for name, val in changes:
            ident = IDS[name]
            # a space keeps the value and its identifier apart for both
            # scalar ("0 !") and vector ("b0101 .") forms
            lines.append(val + " " + ident if val[:1] == "b" else val + ident)
    path = os.path.join(tempfile.mkdtemp(prefix="wf_proto_"), "case.vcd")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return path


def run_case(name, events, expected):
    path = make_vcd(events)
    session = WaveformSession(path, use_cache=False)
    try:
        found = session.check_axi_protocol("write")
        types = [v["type"] for v in found]
        summary = [(v["type"], v["time_ns"]) for v in found]
        ok = sorted(types) == sorted(expected)
        print("  %s  %s: %s" % ("PASS" if ok else "FAIL", name, summary))
        if not ok:
            raise AssertionError("%s: expected %s, got %s" % (name, expected, types))
    finally:
        session.unload()
        os.unlink(path)


def main():
    print("=== protocol checks on synthetic dumps")

    # Legal: valid rises with its data, stall until ready, response after WLAST.
    run_case("clean", [
        (0, [("wvalid", "0"), ("wready", "0"), ("wlast", "0"),
             ("bvalid", "0"), ("bready", "1"), ("wdata", vec(0))]),
        (20, [("wvalid", "1"), ("wdata", vec(0x11)), ("wlast", "1")]),
        (50, [("wready", "1")]),
        (60, [("wvalid", "0"), ("wready", "0")]),
        (80, [("bvalid", "1")]),
        (90, [("bvalid", "0")]),
    ], [])

    # Illegal: WDATA moves while VALID is high and READY is low.
    run_case("data_change", [
        (0, [("wvalid", "0"), ("wready", "0"), ("wlast", "0"),
             ("bvalid", "0"), ("bready", "1"), ("wdata", vec(0))]),
        (20, [("wvalid", "1"), ("wdata", vec(0x11)), ("wlast", "1")]),
        (40, [("wdata", vec(0x22))]),
        (50, [("wready", "1")]),
        (60, [("wvalid", "0"), ("wready", "0")]),
        (80, [("bvalid", "1")]),
        (90, [("bvalid", "0")]),
    ], ["data_stability"])

    # Legal: back-to-back beats, data changes on the handshake edge.
    run_case("beat_data", [
        (0, [("wvalid", "0"), ("wready", "0"), ("wlast", "0"),
             ("bvalid", "0"), ("bready", "1"), ("wdata", vec(0))]),
        (20, [("wvalid", "1"), ("wdata", vec(0x11)), ("wready", "1")]),
        (25, [("wvalid", "0")]),
        (30, [("wvalid", "1"), ("wdata", vec(0x22)), ("wlast", "1")]),
        (35, [("wvalid", "0"), ("wdata", vec(0x33))]),
        (60, [("bvalid", "1")]),
        (70, [("bvalid", "0")]),
    ], [])

    # Illegal: a write response lands before any burst reached WLAST.
    run_case("b_early", [
        (0, [("wvalid", "0"), ("wready", "0"), ("wlast", "0"),
             ("bvalid", "0"), ("bready", "1"), ("wdata", vec(0))]),
        (20, [("wvalid", "1"), ("wdata", vec(0x11)), ("wready", "1")]),
        (30, [("bvalid", "1")]),
        (40, [("wdata", vec(0x22)), ("wlast", "1")]),
        (50, [("wvalid", "0"), ("wready", "0"), ("bvalid", "0")]),
    ], ["bresp_before_wlast"])

    print("\nALL PROTOCOL CHECK TESTS PASSED")


if __name__ == "__main__":
    main()
