#!/usr/bin/env python3
"""E6_guoq_cores vs the main campaign: GUOQ TWO_Q with 4 cores (GUOQ + 3 BQSKit workers) vs 1 core.

Read-only: reads both runs.csv files and the resynthesis-server logs of both runs; writes nothing
unless --out is given (a new file; an existing one is never overwritten).

    python3 repro/analysis/compare_guoq_cores.py                 # from the repo root, defaults below
    python3 repro/analysis/compare_guoq_cores.py --out /tmp/e6_per_circuit.csv

Per circuit it joins (S248, seed 0, 1 h) the main-campaign GUOQ TWO_Q run, the E6 run and QALM
(config a) by circuit name. Metrics as in metrics.py: fidelity 0.999^(total-cx) * 0.99^cx,
reductions relative to the original, fidelity ties |d ln F| <= 1e-12. Failed runs (JVM_OOM) count
with the result recorded in runs.csv, as in the paper.

Resynthesis log (out/resynth_log.txt[.gz] of each job): the server answers one request at a time;
each answer is logged as a "POST /bqskit" line (time = when the answer is sent) after a line with
the call's duration ('time': s). t = 0 is the server's readiness GET just before GUOQ starts.
  answers   number of resynthesis answers within the run
  max_call  longest single resynthesis call (s)
  busy      total time the server spent on answered calls (s)
  max_gap   longest wait between consecutive answers, or from the start to the first answer (s)
  tail      time from the last answer to the end of the budget (s): a call still running at the
            end, or no more requests
"""
import argparse
import csv
import gzip
import json
import math
import os
import re
import statistics
import sys
from datetime import datetime

LN1, LN2 = math.log(0.999), math.log(0.99)
QALM_PARAMS = {"greedy_k": 2, "n_pool": 1, "n_branch": 3, "fixed_k": 0, "enqueue": 0}
BUDGET = 3600
TS = re.compile(r'\[(\d{2}/\w{3}/\d{4} \d{2}:\d{2}:\d{2})\] "(GET|POST) (\S*)')
CALL_TIME = re.compile(r"'time': ([0-9.eE+-]+)\}\s*$")


def load(path, pred):
    out = {}
    with open(path) as f:
        for r in csv.DictReader(f):
            if r["opt_total"] == "":
                continue
            r["params"] = json.loads(r["params"])
            for k in ("orig_total", "orig_cx", "opt_total", "opt_cx", "budget_s", "seed"):
                r[k] = int(r[k])
            if r["suite"] != "S248" or r["budget_s"] != BUDGET or r["seed"] != 0 or not pred(r):
                continue
            if r["circuit"] in out:
                sys.exit(f"{path}: two matching runs for {r['circuit']}")
            out[r["circuit"]] = r
    return out


def is_guoq2q(r):
    return r["optimizer"] == "guoq" and r["params"].get("opt") == "TWO_Q"


def is_qalm(r):
    return r["optimizer"] == "qalm" and all(r["params"].get(k) == v for k, v in QALM_PARAMS.items())


def lnf(r):
    return (r["opt_total"] - r["opt_cx"]) * LN1 + r["opt_cx"] * LN2


def cx_red(r):
    return 100.0 * (r["orig_cx"] - r["opt_cx"]) / r["orig_cx"] if r["orig_cx"] else None


def tot_red(r):
    return 100.0 * (r["orig_total"] - r["opt_total"]) / r["orig_total"]


def better(a, b, metric):
    """+1 if a is better than b, 0 if tied, -1 if worse."""
    if metric == "fid":
        d = lnf(a) - lnf(b)
        return 0 if abs(d) <= 1e-12 else (1 if d > 0 else -1)
    x, y = a["opt_" + metric], b["opt_" + metric]
    return (x < y) - (x > y)


def resynth(jobdir):
    out = os.path.join(jobdir, "out")
    path = next((os.path.join(out, n) for n in ("resynth_log.txt", "resynth_log.txt.gz")
                 if os.path.exists(os.path.join(out, n))), None)
    if path is None:
        return None
    opener = gzip.open if path.endswith(".gz") else open
    t0, answers, calls, workers = None, [], [], 1
    with opener(path, "rt", errors="replace") as f:
        for line in f:
            if line.startswith("BQSKit workers:"):
                workers = int(line.split(":")[1])
                continue
            m = TS.search(line)
            if m:
                t = datetime.strptime(m.group(1), "%d/%b/%Y %H:%M:%S").timestamp()
                if m.group(2) == "GET" and t0 is None:
                    t0 = t
                elif m.group(2) == "POST" and m.group(3).startswith("/bqskit") and t0 is not None:
                    answers.append(t - t0)
                continue
            m = CALL_TIME.search(line)
            if m:
                calls.append(float(m.group(1)))
    if t0 is None:
        return None
    answers = [a for a in answers if a <= BUDGET]
    gaps = [b - a for a, b in zip([0.0] + answers, answers)]
    return {
        "workers": workers,
        "answers": len(answers),
        "max_call": max(calls, default=0.0),
        "busy": sum(calls),
        "max_gap": max(gaps, default=0.0),
        "tail": BUDGET - (answers[-1] if answers else 0.0),
    }


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else float("nan")


def med(xs):
    return statistics.median(xs) if xs else float("nan")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--main", default="repro/results", help="main-campaign results dir (runs.csv)")
    ap.add_argument("--e6", default="repro/results_guoq_cores", help="E6 results dir (runs.csv)")
    ap.add_argument("--main-runs", default="repro/runs", help="main-campaign runs dir (jobs/<id>/out)")
    ap.add_argument("--e6-runs", default="repro/runs_guoq_cores", help="E6 runs dir (jobs/<id>/out)")
    ap.add_argument("--out", help="write a per-circuit CSV here (must not exist)")
    a = ap.parse_args()
    if a.out and os.path.exists(a.out):
        sys.exit(f"{a.out} exists; not overwriting")

    main_csv, e6_csv = os.path.join(a.main, "runs.csv"), os.path.join(a.e6, "runs.csv")
    g1 = load(main_csv, is_guoq2q)
    g4 = load(e6_csv, lambda r: is_guoq2q(r) and r["params"].get("cores") == 4)
    q = load(main_csv, is_qalm)
    circs = sorted(set(g1) & set(g4) & set(q))
    print(f"circuits: main GUOQ 2Q {len(g1)}, E6 {len(g4)}, QALM {len(q)}, joined {len(circs)}")
    for c in circs:
        if (g1[c]["orig_total"], g1[c]["orig_cx"]) != (g4[c]["orig_total"], g4[c]["orig_cx"]):
            sys.exit(f"{c}: different original counts in main and E6")
    for name, d in (("main GUOQ 2Q (1 core)", g1), ("E6 GUOQ 2Q (4 cores)", g4)):
        st = {}
        for c in circs:
            st[d[c]["status"]] = st.get(d[c]["status"], 0) + 1
        print(f"  status {name}: {st}")

    cols = (("GUOQ 2Q, 1 core (main)", g1), ("GUOQ 2Q, 4 cores (E6)", g4), ("QALM (config a)", q))
    print("\nmeans over the joined circuits")
    print(f"  {'':26s} {'fidelity':>9s} {'CX red %':>9s} {'total red %':>12s}")
    for name, d in cols:
        print(f"  {name:26s} {mean(math.exp(lnf(d[c])) for c in circs):9.4f} "
              f"{mean(cx_red(d[c]) for c in circs):9.2f} {mean(tot_red(d[c]) for c in circs):12.2f}")

    print("\nE6 (4 cores) vs main (1 core), per circuit: better / equal / worse")
    for m, label in (("fid", "fidelity"), ("cx", "CX"), ("total", "total")):
        v = [better(g4[c], g1[c], m) for c in circs]
        print(f"  {label:9s} {v.count(1):4d} / {v.count(0):4d} / {v.count(-1):4d}")

    print("\nQALM vs GUOQ 2Q: QALM >= (win or tie) % and > (strict) %")
    for name, d in cols[:2]:
        parts = []
        for m, label in (("fid", "fidelity"), ("cx", "CX"), ("total", "total")):
            v = [better(q[c], d[c], m) for c in circs]
            parts.append(f"{label} {100 * (len(v) - v.count(-1)) / len(v):.1f} / {100 * v.count(1) / len(v):.1f}")
        print(f"  vs {name:24s} " + ";  ".join(parts))

    print("\nmean CX reduction % by original size (n; GUOQ 1 core, GUOQ 4 cores, QALM)")
    for lo, hi, label in ((0, 1000, "< 1k"), (1000, 10000, "1k-10k"), (10000, None, "> 10k")):
        cs = [c for c in circs if g1[c]["orig_total"] >= lo and (hi is None or g1[c]["orig_total"] < hi)]
        print(f"  {label:7s} n={len(cs):3d}  " + "  ".join(f"{mean(cx_red(d[c]) for c in cs):6.2f}" for _, d in cols))

    print("\nruns that did not finish normally (either run)")
    for c in circs:
        if g1[c]["status"] != "OK" or g4[c]["status"] != "OK":
            print(f"  {c:24s} orig cx {g1[c]['orig_cx']:>6}  1 core {g1[c]['status']} cx {g1[c]['opt_cx']:>6}"
                  f"  4 cores {g4[c]['status']} cx {g4[c]['opt_cx']:>6}  QALM cx {q[c]['opt_cx']:>6}")

    rs = {}
    for key, d, runs in (("1", g1, a.main_runs), ("4", g4, a.e6_runs)):
        rs[key] = {c: resynth(os.path.join(runs, "jobs", d[c]["job_id"])) for c in circs}
        missing = [c for c in circs if rs[key][c] is None]
        if missing:
            print(f"\nWARNING: no resynthesis log for {len(missing)} {key}-core runs, e.g. {missing[:3]}")
    print("\nresynthesis server (runs with a log)")
    for key in ("1", "4"):
        s = [v for v in rs[key].values() if v]
        if not s:
            continue
        w = sorted({v["workers"] for v in s})
        print(f"  {key} core(s), BQSKit workers {w}, {len(s)} runs:")
        print(f"    answers per run: median {med([v['answers'] for v in s]):.1f}, "
              f"mean {mean(v['answers'] for v in s):.1f}, max {max(v['answers'] for v in s)}, "
              f"runs with 0 answers {sum(v['answers'] == 0 for v in s)}")
        print(f"    longest single call: median {med([v['max_call'] for v in s]):.0f} s; runs with a call "
              f"> 10 min {sum(v['max_call'] > 600 for v in s)}, > 30 min {sum(v['max_call'] > 1800 for v in s)}")
        print(f"    longest wait between answers: median {med([v['max_gap'] for v in s]):.0f} s; "
              f"runs > 30 min {sum(v['max_gap'] > 1800 for v in s)}")
        print(f"    silent tail (no answer until the end): median {med([v['tail'] for v in s]):.0f} s; "
              f"runs > 30 min {sum(v['tail'] > 1800 for v in s)}, > 50 min {sum(v['tail'] > 3000 for v in s)}")
        print(f"    server busy (sum of call times): median {med([v['busy'] for v in s]):.0f} s")

    if a.out:
        fields = ["circuit", "orig_total", "orig_cx",
                  "g1_status", "g1_total", "g1_cx", "g4_status", "g4_total", "g4_cx", "qalm_total", "qalm_cx",
                  "g1_answers", "g1_max_call_s", "g1_tail_s", "g4_answers", "g4_max_call_s", "g4_tail_s"]
        with open(a.out, "x", newline="") as f:
            w = csv.writer(f)
            w.writerow(fields)
            for c in circs:
                r1, r4 = rs["1"][c] or {}, rs["4"][c] or {}
                w.writerow([c, g1[c]["orig_total"], g1[c]["orig_cx"],
                            g1[c]["status"], g1[c]["opt_total"], g1[c]["opt_cx"],
                            g4[c]["status"], g4[c]["opt_total"], g4[c]["opt_cx"],
                            q[c]["opt_total"], q[c]["opt_cx"],
                            r1.get("answers"), round(r1.get("max_call", 0)), round(r1.get("tail", 0)),
                            r4.get("answers"), round(r4.get("max_call", 0)), round(r4.get("tail", 0))])
        print(f"\nper-circuit table: {a.out}")


if __name__ == "__main__":
    main()
