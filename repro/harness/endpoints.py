"""Run the ROQC -> fixed k=3 search -> ROQC ablation on S26 or S248.

Use a new output directory. Each input has a single opening shared by its
seeds. Only the search is timed. The default is one hour per seed.
"""

import argparse
import csv
import hashlib
import json
import os
import queue
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from statistics import mean

from qasm_count import count_file

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "eccset/Nam_5_3_complete_ECC_set.json"
RULES_SHA = "b2250c4136ad81f2d1d311602de54224a36ecfb72255ee77a7784cc929d85c5b"
THREAD_LIMITS = (
    "OMP_NUM_THREADS",
    "RAYON_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run_driver(cpu, binary, *args, timeout):
    cmd = ["taskset", "-c", str(cpu), str(binary), *map(str, args)]
    result = subprocess.run(
        cmd,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        env={**os.environ, **dict.fromkeys(THREAD_LIMITS, "1")},
    )
    if result.returncode:
        raise RuntimeError(
            f"{cmd} failed ({result.returncode}): {result.stderr[-1500:]}"
        )
    (line,) = [s for s in result.stderr.splitlines() if s.startswith("RESULT ")]
    fields = {}
    for token in line.split()[1:]:
        key, value = token.split("=", 1)
        fields[key] = float(value) if key.endswith("_s") else int(value)
    return fields


def check_file(path, width, total, cx):
    if count_file(path) != {"n_qubits": width, "total": total, "cx": cx}:
        raise ValueError(f"Gate or qubit count mismatch for {path}")
    return digest(path)


def prepare(cpu, args, ref):
    name = ref["name"]
    width = int(ref["n_qubits"])
    path = args.inputs / ref["path"]
    opening = args.out / "starts" / f"{name}.one.qasm"
    first = run_driver(cpu, args.binary, "open", path, opening, timeout=600)
    if (
        first["orig"] != int(ref["total"])
        or first["orig_cx"] != int(ref["cx"])
        or first["start"] > first["orig"]
    ):
        raise ValueError(f"Unexpected original or opening cost for {name}")
    start_sha = check_file(opening, width, first["start"], first["start_cx"])
    return opening, {**first, "start_sha": start_sha}


def run_seed(cpu, args, ref, prepared, seed):
    name = ref["name"]
    width = int(ref["n_qubits"])
    opening, first = prepared
    output = args.out / "out" / f"{name}.{seed}.Qp.qasm"
    fields = run_driver(
        cpu,
        args.binary,
        "search",
        opening,
        output,
        RULES,
        args.suite,
        seed,
        args.seconds,
        timeout=args.seconds + 600,
    )
    if (
        fields["input_gates"] != first["start"]
        or fields["calls"] != 0
        or fields["rules"] != 1453
        or fields["packed"] != int(args.suite == "S248" and first["start"] >= 850)
        or not fields["total"] <= fields["pre"] <= first["start"]
    ):
        raise ValueError(f"Unexpected search counters for {name}, seed {seed}")
    if fields["hit_timeout"] and fields["timer_s"] < args.seconds:
        raise ValueError(f"Early timeout for {name}, seed {seed}")
    if not fields["hit_timeout"] and fields["pre"] != 0:
        raise ValueError(f"Incomplete search for {name}, seed {seed}")

    pre = output.with_suffix(".qasm.pre")
    if pre.exists() != (fields["pre"] != fields["total"]):
        raise ValueError(f"Unexpected closing output for {name}, seed {seed}")
    pre_sha = check_file(
        pre if pre.exists() else output, width, fields["pre"], fields["pre_cx"]
    )
    final_sha = check_file(output, width, fields["total"], fields["cx"])
    previous = first["start"]
    for t in sorted(int(k[4:]) for k in fields if k.startswith("snap")):
        count = fields[f"snap{t}"]
        if not fields["pre"] <= count <= previous:
            raise ValueError(f"Nonmonotone checkpoint at {t}s for {name}")
        previous = count
    return {
        "suite": args.suite,
        "name": name,
        "seed": seed,
        "arm": "Qp",
        "cpu": cpu,
        "cap": args.seconds,
        "k": 3,
        "branch": 3,
        "input_sha": ref["sha256"],
        "pre_sha": pre_sha,
        "output_sha": final_sha,
        **first,
        **fields,
    }


def summarize(rows):
    # Each input has the same number of seeds within one suite.
    def reduction(field, original="orig"):
        return 100 * mean((r[original] - r[field]) / r[original] for r in rows)

    return {
        "inputs": len({r["name"] for r in rows}),
        "runs": len(rows),
        "opening_pct": reduction("start"),
        "search_pct": reduction("pre"),
        "final_pct": reduction("total"),
        "final_cx_pct": reduction("cx", "orig_cx"),
        "in_loop_roqc_calls": sum(r["calls"] for r in rows),
        "improved_after_budget": sum(r[f"snap{r['cap']}"] != r["pre"] for r in rows),
    }


def main(args):
    with (ROOT / "repro/inputs" / f"{args.suite}.csv").open(newline="") as f:
        manifest = {r["name"]: r for r in csv.DictReader(f)}
    names = list(manifest) if args.all else args.name
    if len(set(names)) != len(names) or not set(names) <= manifest.keys():
        raise ValueError("Choose distinct circuit names from the selected suite")
    allowed = os.sched_getaffinity(0)
    cpus = [int(c) for c in args.cpus.split(",")] if args.cpus else [min(allowed)]
    if len(set(cpus)) != len(cpus) or not set(cpus) <= allowed:
        raise ValueError("Choose distinct logical CPUs available to this process")
    if args.seconds <= 0:
        raise ValueError("The budget must be positive")
    args.binary = args.build.resolve() / "test_endpoints"
    if not os.access(args.binary, os.X_OK):
        raise FileNotFoundError(f"Build the test_endpoints target first: {args.binary}")
    if digest(RULES) != RULES_SHA:
        raise ValueError(f"Unexpected Nam rule file: {RULES}")
    for name in names:
        ref = manifest[name]
        source = args.inputs / ref["path"]
        if not source.is_file():
            raise FileNotFoundError(
                f"{source} is missing. For S248 run repro/inputs/fetch_guoq_benchmarks.sh"
            )
        if digest(source) != ref["sha256"]:
            raise ValueError(f"Input digest mismatch for {name}")

    seeds = [0, 1] if args.suite == "S26" else [0]
    args.out.mkdir(parents=True, exist_ok=False)
    (args.out / "starts").mkdir()
    (args.out / "out").mkdir()
    settings = {
        "suite": args.suite,
        "names": names,
        "seeds": seeds,
        "cpus": cpus,
        "seconds": args.seconds,
        "k": 3,
        "branch": 3,
        "pool": 1,
        "arm": "Qp",
        "rules_sha": RULES_SHA,
        "binary_sha": digest(args.binary),
        "library_sha": digest(args.binary.parent / "libquartz_runtime.so"),
    }
    (args.out / "endpoints.json").write_text(json.dumps(settings, indent=2) + "\n")

    pins = queue.Queue()
    for cpu in cpus:
        pins.put(cpu)

    def task(fn, name, *params):
        cpu = pins.get()
        try:
            return fn(cpu, args, manifest[name], *params)
        finally:
            pins.put(cpu)

    rows = []
    with (
        ThreadPoolExecutor(max_workers=len(cpus)) as pool,
        (args.out / "endpoints.csv").open("x", newline="") as f,
    ):
        # Finish and validate the common openings before starting any timer.
        openings = [pool.submit(task, prepare, name) for name in names]
        prepared = {
            name: job.result() for name, job in zip(names, openings, strict=True)
        }
        futures = [
            pool.submit(task, run_seed, name, prepared[name], seed)
            for name in names
            for seed in seeds
        ]
        print(
            f"{len(futures)} searches, {args.seconds}s each, workers: {len(cpus)}",
            flush=True,
        )
        try:
            for future in as_completed(futures):
                row = future.result()
                if not rows:
                    writer = csv.DictWriter(f, list(row))
                    writer.writeheader()
                writer.writerow(row)
                f.flush()
                rows.append(row)
                sizes = " -> ".join(
                    str(row[key]) for key in ("orig", "start", "pre", "total")
                )
                print(f"{row['name']} seed {row['seed']}: {sizes}", flush=True)
        except BaseException:
            for future in futures:
                future.cancel()
            raise
    summary = json.dumps(summarize(rows), indent=2)
    (args.out / "summary.json").write_text(summary + "\n")
    print(summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["S26", "S248"], required=True)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument(
        "--all", action="store_true", help="run all inputs in the suite"
    )
    choice.add_argument("--name", action="append", help="input name, repeatable")
    parser.add_argument("--out", required=True, type=Path, help="new output directory")
    parser.add_argument(
        "--seconds", type=int, default=3600, help="search time per seed (default 3600)"
    )
    parser.add_argument(
        "--cpus", help="logical CPU IDs separated by commas (default one worker)"
    )
    parser.add_argument("--build", type=Path, default=ROOT / "build")
    parser.add_argument(
        "--inputs", type=Path, default=ROOT, help="root containing the input files"
    )
    main(parser.parse_args())
