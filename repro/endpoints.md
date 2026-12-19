# ROQC at the two endpoints of search

This ablation tests whether search can find the same simplifications when ROQC
runs only at the beginning and the end. It uses the existing QALM sampler and
best-first queue. The runner is independent of the paper campaign and leaves
`repro/results/` untouched.

## Build and check

From the root of this branch, use the [artifact build requirements](../README.md#requirements).
The runner uses Python 3.12 or newer and Linux `taskset`. Large S248 runs
also need the LZ4 library at configure time (on Ubuntu, `liblz4-dev`).
The rest of the project can build without LZ4.

```sh
uv sync
export RUSTUP_TOOLCHAIN=1.94.1-x86_64-unknown-linux-gnu
cmake -S . -B build -DRust_TOOLCHAIN="$RUSTUP_TOOLCHAIN" \
  -DPython_EXECUTABLE="$PWD/.venv/bin/python"
cmake --build build -j4 --target test_endpoints test_rotation_precision
ctest --test-dir build --output-on-failure
```

The precision test covers decimal serialization, distinct rotation keys, angles
near a multiple of π/4, small nonzero rotations, and a long sum of π/4 rotations.
The endpoint test checks a fixed number of rounds on the shipped `mod5_4`
input. With LZ4 available it also compares both queue representations on
one graph using the same seed.

## Run

For a short check, run both S26 seeds on one input. Choose a fresh output
directory for each invocation.

```sh
.venv/bin/python repro/harness/endpoints.py --suite S26 --name mod5_4 \
  --seconds 2 --out repro/runs/endpoints-smoke
```

For the full experiment, omit `--seconds`. The default is 3,600 seconds per
input and seed. The two commands below launch 52 and 248 searches respectively.
One worker is used by default. To run several searches in parallel, add
`--cpus 0,1,2,3` with CPU IDs available to your process. Large circuits can
consume several GiB per worker.

```sh
.venv/bin/python repro/harness/endpoints.py --suite S26 --all \
  --out repro/runs/endpoints-S26

bash repro/inputs/fetch_guoq_benchmarks.sh
.venv/bin/python repro/harness/endpoints.py --suite S248 --all \
  --out repro/runs/endpoints-S248
```

Use `--name` repeatedly to select a subset. `--build` selects a different CMake
build directory. `--inputs` selects another artifact root containing the same
input files. The runner checks the rule file and each input against their
SHA-256 digests before launching searches.

## Protocol

1. Call `roqc_checked(false)` once on the original circuit. Keep the result
   only if the total gate count decreases. Write the opening once and reload
   it for each seed. S26 uses seeds 0 and 1. S248 uses seed 0.
2. Skip both greedy stages. Run a single pass of `Graph::optimize_qalm` with
   total gate count as the objective, 1,453 directed Nam (5,3) rewrites, one
   parent per round, up to three branches per parent, and up to three rewrites
   per branch. The first step samples globally. Later steps prefer operations
   introduced by the previous rewrite. The repeat tolerance is 1.5 and the
   cost cap is 105% of the opening gate count.
3. Disable only the call to ROQC at the end of each branch. Intermediate
   rewrites can improve the incumbent. Eligible branch endpoints enter the
   queue even if cost increased. The queue shrinks from over 2,000 candidates
   to 1,000 and reseeds from the incumbent when empty. S248 openings with
   at least 850 gates use lossless LZ4 storage for queued graphs. Packing
   and restoration count against the search budget.
4. Apply ROQC once to the best circuit found, keeping only a strict reduction.
   Opening, closing, rule loading, and output writes are outside the budget.
   The fixed time limit allows the number of branches explored to vary across
   machines. The optional final argument to the native driver caps rounds for
   regression tests. The experiment runner never sets it.

## Files in the output directory

| File | Contents |
| --- | --- |
| `endpoints.json` | Inputs, seeds, budget, CPUs, rule and binary digests |
| `endpoints.csv` | One row per completed search, with gate counts, timing, search counters and circuit hashes |
| `summary.json` | Mean reductions from the original input at each stage and total in-loop ROQC calls |
| `starts/NAME.one.qasm` | Shared opening circuit |
| `out/NAME.SEED.Qp.qasm` | Final circuit |
| `out/NAME.SEED.Qp.qasm.pre` | Best circuit before closing, saved separately only if closing reduced the count |
| `out/NAME.SEED.Qp.qasm.tT` | Incumbent at T seconds, before closing |

In `endpoints.csv`, `orig`, `start`, `pre` and `total` track total gate counts.
`orig_cx`, `start_cx`, `pre_cx` and `cx` are the corresponding CX counts.
`calls` records in-loop ROQC calls and must be zero. The summary averages
per-input reductions with equal weight per seed and input. For a one-hour run
the snapshots are at 30, 60, 300, 600, 1200, 1800, 2700 and 3600 seconds.
The driver saves them after the search. `improved_after_budget` counts runs
in which the returned incumbent beat the snapshot at the time limit.

The runner checks file digests, widths, counts and search invariants. Independent
circuit equivalence checking is a separate step.

## Rotation precision

Quartz now writes non-grid angles with 17 decimal places and uses a 10⁻¹²
tolerance for stored parameters (Rz stores a half-angle). The visited-set key
uses 10⁻¹²-radian bins for arbitrary angles. ROQC uses a 10⁻¹²-radian tolerance
and adds exact multiples of π/4 on their grid modulo 2π in rotation merging
and Z propagation. As before, global phase is immaterial.
