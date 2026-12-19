"""Short endpoint regression on the shipped inputs. No S248 download required."""

import argparse
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from endpoints import ROOT, RULES, run_driver
from qasm_count import count_file


def check(binary, directory, packed):
    cpu = min(os.sched_getaffinity(0))

    def run(*args):
        return run_driver(cpu, binary, *args, timeout=90)

    start = directory / "start.qasm"
    final = directory / "final.qasm"
    pre = directory / "final.qasm.pre"
    one = run("open", ROOT / "circuit/nam_circs/mod5_4.qasm", start)
    # Fixed round count makes this independent of the machine's speed. The
    # pinned Linux/GCC experiment found improvements at all three stages.
    r = run("search", start, final, RULES, "S26", 1, 60, 80)
    assert (one["orig"], one["start"], r["pre"], r["total"]) == (63, 51, 49, 45)
    assert r["input_gates"] == one["start"] == count_file(start)["total"]
    assert (r["rounds"], r["branches"], r["pushes"], r["calls"]) == (80, 240, 239, 0)
    assert r["pre"] == count_file(pre)["total"]
    assert r["total"] == count_file(final)["total"]
    assert pre.read_bytes() == (directory / "final.qasm.t60").read_bytes()
    closed = directory / "one-more.qasm"
    run("open", pre, closed)
    assert closed.read_bytes() == final.read_bytes()

    if packed:
        # Use one and the same large graph with both storage policies. The
        # suite argument here selects the queue, not a different input file.
        run("open", ROOT / "circuit/nam_circs/gf2^9_mult.qasm", start)
        a = directory / "live.qasm"
        b = directory / "packed.qasm"
        live = run("search", start, a, RULES, "S26", 0, 60, 6)
        stored = run("search", start, b, RULES, "S248", 0, 60, 6)
        assert live["packed"] == 0 and stored["packed"] == 1
        for key in ("rounds", "branches", "trials", "pushes", "pre", "total", "calls"):
            assert live[key] == stored[key], key
        assert a.read_bytes() == b.read_bytes()


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with Python assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--packed", action="store_true")
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        check(args.binary, Path(tmp), args.packed)
