#!/usr/bin/env python3
"""Generate a simple test VCD file for waveform_core validation."""

def generate_test_vcd(path):
    """Generate a VCD with a simple valid-ready pipeline."""
    lines = []
    lines.append("$date")
    lines.append("   September 01, 2026")
    lines.append("$end")
    lines.append("$version")
    lines.append("   Test VCD Generator 1.0")
    lines.append("$end")
    lines.append("$timescale")
    lines.append("   1ps")
    lines.append("$end")
    lines.append("$scope module tb $end")
    lines.append("$scope module dut $end")
    lines.append("$var wire 1 ! clk $end")
    lines.append("$var wire 1 \" rst_n $end")
    lines.append("$var wire 2 # mode $end")
    lines.append("$var wire 1 $ valid_in $end")
    lines.append("$var wire 1 % ready_in $end")
    lines.append("$var wire 1 & valid_out $end")
    lines.append("$var wire 36 ' result $end")
    lines.append("$var wire 1 ( idle $end")
    lines.append("$upscope $end")
    lines.append("$upscope $end")
    lines.append("$enddefinitions $end")

    # Initial values
    lines.append("#0")
    lines.append("0!")
    lines.append("0\"")
    lines.append("b00 #")
    lines.append("0$")
    lines.append("0%")
    lines.append("0&")
    lines.append("b000000000000000000000000000000000000 '")
    lines.append("1(")

    # Reset release at 100ps
    lines.append("#100")
    lines.append("1\"")

    # Clock toggling every 50ps (100ps period)
    # Transaction 1: valid_in at 200ps, result at 500ps
    t = 150
    clk_val = 1
    for cycle in range(20):
        lines.append(f"#{t}")
        clk_val = 1 - clk_val
        lines.append(f"{clk_val}!")

        # Transaction 1: valid_in high at cycle 2 (t=250)
        if cycle == 2:
            lines.append("1$")
            lines.append("b01 #")  # mode = 01
        if cycle == 3:
            lines.append("0$")
        if cycle == 5:
            lines.append("1&")
            lines.append("b000000000000000000000000000011111010 '")  # result = 1010 (0xA)
            lines.append("0(")
        if cycle == 6:
            lines.append("1%")  # ready
        if cycle == 7:
            lines.append("0&")
            lines.append("1(")
            lines.append("0%")

        # Transaction 2: valid_in at cycle 10, result at cycle 13
        if cycle == 10:
            lines.append("1$")
            lines.append("b10 #")  # mode = 10
        if cycle == 11:
            lines.append("0$")
        if cycle == 13:
            lines.append("1&")
            lines.append("b000000000000000000000000000101010101 '")  # result = 0x55
            lines.append("0(")
        if cycle == 14:
            lines.append("1%")
        if cycle == 15:
            lines.append("0&")
            lines.append("1(")
            lines.append("0%")

        t += 50

    # End
    lines.append(f"#{t}")

    with open(path, 'w') as f:
        f.write('\n'.join(lines))
    print(f"Generated test VCD: {path}")
    print(f"  Signals: clk, rst_n, mode, valid_in, ready_in, valid_out, result, idle")
    print(f"  Transactions: 2 (valid_out at ~500ps and ~1300ps)")
    print(f"  Max time: {t}ps")


if __name__ == "__main__":
    import os
    out = os.path.join(os.path.dirname(__file__), "test_waveform.vcd")
    generate_test_vcd(out)
