#!/usr/bin/env python3
"""Supplementary experiment E6_guoq_cores: GUOQ TWO_Q with several cores per job.

In the main campaign every job gets one core. In GUOQ's two-qubit mode that core is shared by
GUOQ's search and its BQSKit resynthesis server (measured on 4gt4-v0_73: about 50/50). This
script re-runs the main plan's GUOQ TWO_Q jobs with C cores per container, GUOQ plus C-1 BQSKit
workers (RESYNTH_WORKERS, read by baselines/resynth_1core.py), and otherwise exactly as in the
main campaign: same image, circuit, budget, seed, 32 GiB memory cap, docker options and slice.

The main scheduler (sched.py) assumes one core per job, so these jobs are run by this separate,
simpler launcher. It writes the scheduler's job-directory layout (job.json, launch.json, out/,
done.json; summarize() decides the status), so `run.py collect` and `verify.py` process the
results unchanged when pointed at its runs dir (REPRO_RUNS_DIR / --runs) and a separate --out.

  plan: launch_multicore.py plan --from repro/runs/plan.jsonl --cores 4 -o repro/runs_guoq_cores/plan.jsonl
                                 [--circuits a,b] [--budget-override 120]
  run:  launch_multicore.py run --plan repro/runs_guoq_cores/plan.jsonl --runs repro/runs_guoq_cores
                                [--priors repro/results/runs.csv] [--mem-budget-gib 200] [--max-jobs N]

`plan` derives the jobs from the main plan: same fields plus params.cores = C, experiments =
[E6_guoq_cores] and source_job_id (the main-campaign job). Because params differ, the job ids
differ from every main-campaign job. It never overwrites an existing plan file.

`run` splits the campaign's job cores (cores.jobs) into groups of C consecutive cores on one NUMA
node (cores that do not fill a group stay unused; SMT siblings stay idle as in the main campaign)
and runs one container per group. Memory admission: a job is started only if the expected peaks
of all running jobs plus its own stay within --mem-budget-gib and MemAvailable is above 24 GiB;
the expected peak is 1.5x the cgroup peak of the same circuit's main-campaign run (--priors,
at least 2 GiB; 32 GiB if unknown). A container is killed 120 s after budget + 900 s (the main
scheduler's wall limit). The run can be restarted: jobs with done.json are skipped, an unfinished
job directory is moved to <id>.restart<unix time> and the job is run again; it refuses to start
while containers of the runs dir exist or another instance holds the lock.
Progress goes to stdout (one line per launch/finish, a status line every 5 minutes).
"""
import argparse
import csv
import fcntl
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jobs as jobsmod  # noqa: E402
from collect import summarize  # noqa: E402
from sched import (REPO, WANT_CPU_MODE, cpu_mode, docker, mem_available_gib, parse_cpuset,  # noqa: E402
                   sh, write_json)

EXPERIMENT = "E6_guoq_cores"
GIB = 2**30
CAP_GIB = 32
WALL_MARGIN_S = 900   # wall limit = budget + this (the main scheduler's default margin)
KILL_GRACE_S = 120    # a container is killed this long after its wall limit (as in sched.py)
PAUSE_BELOW_GIB = 24
POLL_S = 10
STATUS_EVERY_S = 300


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), msg, flush=True)


# ---------------------------------------------------------------- plan

def make_plan(source_jobs, cores, circuits=None, budget_override=None, suite="S248"):
    out = {}
    for job in source_jobs:
        if job["optimizer"] != "guoq" or job["params"].get("opt") != "TWO_Q" or job["suite"] != suite:
            continue
        if circuits is not None and job["circuit"] not in circuits:
            continue
        new = dict(job)
        new["params"] = dict(job["params"], cores=cores)
        new["experiments"] = [EXPERIMENT]
        new["source_job_id"] = job["job_id"]
        if budget_override:
            new["budget_s"] = budget_override
        new["job_id"] = jobsmod.job_id(new)
        out.setdefault(new["job_id"], new)
    return list(out.values())


def cmd_plan(a):
    if os.path.exists(a.output):
        sys.exit(f"{a.output} exists; refusing to overwrite it")
    with open(a.source) as f:
        src = [json.loads(line) for line in f if line.strip()]
    circuits = set(a.circuits.split(",")) if a.circuits else None
    plan = make_plan(src, a.cores, circuits, a.budget_override, a.suite)
    if not plan:
        sys.exit("no GUOQ TWO_Q jobs selected")
    if circuits and len({j["circuit"] for j in plan}) != len(circuits):
        sys.exit(f"circuits not found: {sorted(circuits - {j['circuit'] for j in plan})}")
    os.makedirs(os.path.dirname(os.path.abspath(a.output)), exist_ok=True)
    with open(a.output, "x") as f:
        for j in plan:
            f.write(json.dumps(j) + "\n")
    print(f"{len(plan)} jobs ({a.cores} cores each, budget {plan[0]['budget_s']} s) -> {a.output}")


# ---------------------------------------------------------------- run

def core_groups(job_cores, numa_split, cores):
    """Groups of `cores` consecutive job cores, each on one NUMA node."""
    groups = []
    for node in (0, 1):
        cs = sorted(c for c in job_cores if (c >= numa_split) == bool(node))
        for i in range(0, len(cs) - cores + 1, cores):
            g = cs[i:i + cores]
            if g[-1] - g[0] == cores - 1:  # consecutive
                groups.append(g)
    return groups


def load_priors(path):
    """main-campaign job id -> cgroup peak (GiB)."""
    if not path or not os.path.exists(path):
        return {}
    with open(path, newline="") as f:
        return {r["job_id"]: float(r["cgroup_peak_bytes"]) / GIB
                for r in csv.DictReader(f) if r.get("cgroup_peak_bytes")}


def prior_gib(job, priors):
    peak = priors.get(job.get("source_job_id"))
    return CAP_GIB if peak is None else min(CAP_GIB, max(2.0, 1.5 * peak))


class Launcher:
    def __init__(self, a):
        self.cfg = jobsmod.load_campaign()
        self.runs = os.path.abspath(a.runs)
        self.cores = parse_cpuset(self.cfg["cores"]["jobs"])
        with open(a.plan) as f:
            self.plan = [json.loads(line) for line in f if line.strip()]
        self.C = self.plan[0]["params"]["cores"]
        if any(j["params"].get("cores") != self.C for j in self.plan):
            sys.exit("plan mixes core counts")
        self.groups = core_groups(self.cores, self.cfg["numa_of_core"]["split"], self.C)
        if a.max_jobs:
            self.groups = self.groups[:a.max_jobs]
        self.priors = load_priors(a.priors)
        self.mem_budget = a.mem_budget_gib
        self.pause_below = a.pause_below_gib
        self.allow_cpu_mode = a.allow_cpu_mode
        self.running = {}   # job_id -> dict(group, name, start, prior)
        self.counts = {}

    def jobdir(self, jid):
        return os.path.join(self.runs, "jobs", jid)

    def name(self, jid):
        return f"qalmrepro-{jid}"

    def check_cpu_mode(self):
        mode = cpu_mode(self.cores)
        if mode != WANT_CPU_MODE and not self.allow_cpu_mode:
            sys.exit(f"CPU mode {mode} != {WANT_CPU_MODE}: run repro/env/set_cpu_mode.sh fixed")
        return mode

    def check_no_containers(self):
        r = docker("ps", "-a", "--format", "{{.Names}}")
        if r.returncode != 0:
            sys.exit(f"docker ps failed: {r.stderr.strip()[:200]}")
        mine = {self.name(j["job_id"]) for j in self.plan}
        live = [n for n in r.stdout.split() if n in mine]
        if live:
            sys.exit(f"containers of this plan exist (another launcher running?): {live[:5]}")

    def launch(self, job, group, prior, mode):
        jid = job["job_id"]
        d = self.jobdir(jid)
        os.makedirs(os.path.join(d, "out"))
        cpuset = ",".join(map(str, group))
        spec = dict(job, repo_root=REPO, wall_limit_s=job["budget_s"] + WALL_MARGIN_S,
                    docker_args=jobsmod.docker_args_for(job), cpuset=cpuset, resynth_workers=self.C - 1)
        write_json(os.path.join(d, "job.json"), spec, indent=1)
        name = self.name(jid)
        docker("rm", "-f", name)
        cap_str = f"{CAP_GIB * 1024}m"
        cmd = ["sudo", "-n", "timeout", "-k", "10", "300", "docker", "run", "-d", "--name", name,
               "--cgroup-parent=qalmrepro.slice", f"--cpuset-cpus={cpuset}", f"--memory={cap_str}",
               f"--memory-swap={cap_str}", "--network=none", "--ulimit", "core=0", "--oom-score-adj=500",
               "-e", f"HOST_UID={os.getuid()}", "-e", f"HOST_GID={os.getgid()}",
               "-e", f"RESYNTH_WORKERS={self.C - 1}",
               "-v", f"{os.path.dirname(job['input_path'])}:/in:ro",
               "-v", f"{os.path.join(REPO, 'repro/baselines')}:/repro:ro",
               "-v", f"{d}/out:/out", "-w", "/out", self.cfg["docker_image"],
               "/opt/conda/bin/python", "/repro/entry.py", *spec["docker_args"]]
        now = time.time()
        launch = {"job_id": jid, "kind": "docker", "name": name, "core": group[0], "cores": group,
                  "numa": int(group[0] >= self.cfg["numa_of_core"]["split"]), "host": os.uname().nodename,
                  "attempt": 1, "start_unix": now, "prior_gib": round(prior, 3), "cap_gib": CAP_GIB,
                  "cpu_mode": mode, "binaries": {}, "docker_image": self.cfg["docker_image"],
                  "resynth_workers": self.C - 1, "launcher": "launch_multicore.py", "cmd": cmd}
        write_json(os.path.join(d, "launch.json"), launch, indent=1)
        r = sh(cmd, timeout=330)
        if r.returncode != 0:
            log(f"launch failed {jid}: {r.stderr.strip()[:300]}")
            os.rename(d, f"{d}.launchfail{int(now)}")
            return False
        self.running[jid] = {"group": group, "name": name, "start": now, "prior": prior}
        log(f"launch {jid} {job['circuit']} on cores {cpuset} (expected peak {prior:.1f} GiB); "
            f"running {len(self.running)}")
        return True

    def state(self, name):
        """-> None (unknown), "running", or a dict of the exited container's state."""
        r = docker("inspect", "-f", "{{.State.Running}} {{.State.OOMKilled}} {{.State.ExitCode}} "
                   "{{.State.StartedAt}} {{.State.FinishedAt}}", name)
        parts = r.stdout.split()
        if r.returncode != 0:
            return {} if "No such" in (r.stderr + r.stdout) else None
        if len(parts) < 5:
            return None
        if parts[0] != "false":
            return "running"
        return {"docker_oom_killed": parts[1] == "true", "docker_exit": int(parts[2]),
                "docker_started": parts[3], "docker_finished": parts[4]}

    def finish(self, jid, docker_info):
        info = self.running.pop(jid)
        job = self.by_id[jid]
        d = self.jobdir(jid)
        try:
            with open(os.path.join(d, "launch.json")) as f:
                launch = json.load(f)
            launch.update(docker_info)
            write_json(os.path.join(d, "launch.json"), launch, indent=1)
            row, _, _ = summarize(job, d, launch)
            status = row["status"]
            rec = {"status": status, "finished_unix": time.time(), "cap_gib": CAP_GIB,
                   "rss_gib": round((row.get("peak_rss_kb") or 0) * 1024 / GIB, 3),
                   "cgroup_peak_gib": round((row.get("cgroup_peak_bytes") or 0) / GIB, 3)}
        except Exception as e:  # report, never hide
            status, rec = "COLLECT_ERROR", {"status": "COLLECT_ERROR", "finished_unix": time.time(),
                                            "error": repr(e)[:300]}
        write_json(os.path.join(d, "done.json"), rec)
        self.counts[status] = self.counts.get(status, 0) + 1
        log(f"finish {jid} {job['circuit']}: {status} after {(time.time() - info['start']) / 60:.1f} min"
            + (f", opt_cx {row.get('opt_cx')}" if status != "COLLECT_ERROR" else f" ({rec.get('error')})"))

    def run(self):
        os.makedirs(os.path.join(self.runs, "jobs"), exist_ok=True)
        lock = open(os.path.join(self.runs, "launch_multicore.lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit("another launch_multicore.py holds the lock of this runs dir")
        mode = self.check_cpu_mode()
        self.check_no_containers()
        self.by_id = {j["job_id"]: j for j in self.plan}
        queue = []
        for j in self.plan:
            d = self.jobdir(j["job_id"])
            if os.path.exists(os.path.join(d, "done.json")):
                continue
            if os.path.exists(d):  # interrupted earlier: keep it as a record, run the job again
                os.rename(d, f"{d}.restart{int(time.time())}")
            queue.append(j)
        log(f"plan {len(self.plan)} jobs, {len(self.plan) - len(queue)} already done, {len(queue)} to run; "
            f"{len(self.groups)} groups of {self.C} cores (GUOQ + {self.C - 1} BQSKit workers), "
            f"memory budget {self.mem_budget} GiB, CPU mode {mode}")
        last_status = 0.0
        while queue or self.running:
            now = time.time()
            for jid in list(self.running):  # reap
                if now - self.running[jid]["start"] < 15:
                    continue
                st = self.state(self.running[jid]["name"])
                if st is None or st == "running":
                    if st == "running" and now - self.running[jid]["start"] > \
                            self.by_id[jid]["budget_s"] + WALL_MARGIN_S + KILL_GRACE_S:
                        log(f"wall limit: killing container {jid}")
                        docker("kill", self.running[jid]["name"])
                    continue
                if st:
                    docker("rm", self.running[jid]["name"])
                self.finish(jid, st)
            busy = {c for info in self.running.values() for c in info["group"]}
            free = [g for g in self.groups if not set(g) & busy]
            waiting = ""
            while queue and free:  # admit
                job = queue[0]
                prior = prior_gib(job, self.priors)
                expected = sum(i["prior"] for i in self.running.values())
                avail = mem_available_gib()
                # a job larger than the whole budget still runs, alone (never wait forever)
                if self.running and expected + prior > self.mem_budget:
                    waiting = f"memory budget ({expected:.0f} + {prior:.0f} > {self.mem_budget:g} GiB)"
                    break
                if avail < self.pause_below:
                    waiting = f"MemAvailable {avail:.0f} GiB < {self.pause_below:g} GiB"
                    break
                mode = cpu_mode(self.cores)
                if mode != WANT_CPU_MODE and not self.allow_cpu_mode:
                    waiting = f"CPU mode {mode} != {WANT_CPU_MODE}"
                    break
                queue.pop(0)
                if self.launch(job, free.pop(0), prior, mode):
                    time.sleep(5)  # stagger launches, as the main scheduler does
            if now - last_status >= STATUS_EVERY_S:
                last_status = now
                log(f"status: done {sum(self.counts.values())}, running {len(self.running)}, queued {len(queue)}, "
                    f"MemAvailable {mem_available_gib():.0f} GiB | {dict(sorted(self.counts.items()))}"
                    + (f" | not launching: {waiting}" if waiting else ""))
            time.sleep(POLL_S)
        log(f"launcher finished: {dict(sorted(self.counts.items()))}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("plan")
    s.add_argument("--from", dest="source", required=True, help="main plan (repro/runs/plan.jsonl)")
    s.add_argument("--cores", type=int, required=True)
    s.add_argument("--suite", default="S248")
    s.add_argument("--circuits")
    s.add_argument("--budget-override", type=int, help="smoke tests only")
    s.add_argument("-o", "--output", required=True)
    s = sub.add_parser("run")
    s.add_argument("--plan", required=True)
    s.add_argument("--runs", required=True, help="runs dir of this experiment (not repro/runs)")
    s.add_argument("--priors", default=os.path.join(REPO, "repro", "results", "runs.csv"),
                   help="main campaign runs.csv (expected memory per circuit)")
    s.add_argument("--mem-budget-gib", type=float, default=200)
    s.add_argument("--max-jobs", type=int, help="at most this many containers at once")
    s.add_argument("--pause-below-gib", type=float, default=PAUSE_BELOW_GIB,
                   help=f"do not launch while MemAvailable is below this (default {PAUSE_BELOW_GIB})")
    s.add_argument("--allow-cpu-mode", action="store_true", help=argparse.SUPPRESS)
    a = p.parse_args()
    if a.cmd == "plan":
        if a.cores < 2:
            sys.exit("--cores must be at least 2 (one core is the main campaign)")
        cmd_plan(a)
    else:
        raw = jobsmod.load_yaml(os.path.join(jobsmod.REPRO, "config", "campaign.yaml"))
        main_runs = os.path.join(REPO, raw.get("runs_dir", "repro/runs"))  # ignores REPRO_RUNS_DIR
        if os.path.abspath(a.runs) == os.path.abspath(main_runs):
            sys.exit("--runs must not be the main campaign's runs dir")
        Launcher(a).run()


if __name__ == "__main__":
    main()
