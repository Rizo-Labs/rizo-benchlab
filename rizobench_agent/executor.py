"""Execute one benchmark job locally: policy-checked, deadline-bounded, abortable, with incremental persistence so a
crash or restart can still report what finished."""
import json
import os
import shutil
import threading
import time
from pathlib import Path

from benchcore import benchmarks, inventory
from benchcore.runner import Cancelled, Ctx, PolicyRefused, Skipped, StepTimeout, ToolError

from . import AGENT_VERSION, state


def _read_power(power_file):
    try:
        d = json.loads(Path(power_file).read_text())
        if time.time() - d.get("ts", 0) < 10:
            return d
    except (OSError, ValueError):
        pass
    return None


class JobRunner:
    def __init__(self, job, cfg, policy, paths, facts):
        self.job = job
        self.run_id = int(job["run_id"])
        self.cfg = cfg
        self.policy = policy
        self.paths = paths
        self.facts = facts
        self.scratch_base = Path(policy.scratch[cfg["scratch"]])
        self.workroot = self.scratch_base / f"rizobench-job-{self.run_id}"
        timeout = min(int(job.get("timeout_s") or policy.d["max_job_seconds"]), policy.d["max_job_seconds"])
        self.deadline = time.time() + timeout
        self.timeout_s = timeout
        self._abort = None
        self._abort_status = None
        self._memory_check_at = 0.0
        self.lock = threading.Lock()
        self.tests = [{"test_id": t, "seq": i, "status": "queued"} for i, t in enumerate(cfg["tests"])]
        self.current_step = ""
        self.started = None
        self.finished = None
        self.result = None
        self.env = {}

    # ---- control (thread-safe)
    def abort(self, reason, status):
        with self.lock:
            if not self._abort:
                self._abort, self._abort_status = reason, status

    def _abort_reason(self):
        with self.lock:
            if self._abort:
                return self._abort
        if time.time() > self.deadline:
            self.abort(f"job exceeded its {self.timeout_s}s wall-clock limit", "timeout")
            return self._abort
        if self.facts.get("platform") == "macos" and time.monotonic() >= self._memory_check_at:
            from benchcore import darwin
            self._memory_check_at = time.monotonic() + 3
            facts = darwin.host_facts()
            available = facts.get("mem_available_kib")
            if available is None:
                self.abort("macOS memory headroom could not be verified", "interrupted")
            elif facts.get("memory_pressure_level") not in (None, 0, 1):
                self.abort("macOS memory pressure is elevated", "interrupted")
            elif available < self.policy.d["min_free_mem_mb"] * 1024:
                self.abort("macOS memory headroom fell below the local reserve", "interrupted")
            if self._abort:
                return self._abort
        return None

    def progress_payload(self):
        with self.lock:
            return {"status": "running", "current_step": self.current_step[:200],
                    "tests": [{k: t.get(k) for k in ("test_id", "status", "started", "finished", "error")} for t in self.tests]}

    # ---- process bookkeeping for orphan reaping after a crash
    def _spawned(self, pgid, tool):
        state.update(self.paths, lambda s: s.setdefault("pgids", []).append(pgid))

    def _exited(self, pgid):
        state.update(self.paths, lambda s: s.__setitem__("pgids", [p for p in s.get("pgids", []) if p != pgid]))

    # ---- execution
    def run(self):
        try:
            self._run()
        except Exception as e:  # never leave the job without a result
            self.result = self._final("failed", f"agent internal error: {type(e).__name__}: {e}")

    def _run(self):
        self.started = time.time()
        bin_dir = self.paths["bin"]
        load = {k: self.facts.get(k) for k in ("loadavg", "cpu_busy_pct") if self.facts.get(k) is not None}
        self.env = {"tool_versions": benchmarks.tool_versions(bin_dir), **(load or inventory.load_sample()),
                    "platform": benchmarks.PLATFORM, "mem_available_kib": self.facts.get("mem_available_kib"), "agent_version": AGENT_VERSION,
                    "benchlab_version": AGENT_VERSION, "policy": self.policy.public(), "facts": self.facts,
                    "timeout_s": self.timeout_s}
        inv = inventory.collect(priv_file=self.paths["priv_inventory"], scratch_dirs=self.policy.scratch, bin_dir=self.paths.get("bin"), gpu_enabled="gpu" in self.policy.d["allowed_categories"],
                                power_file=self.paths["power"])
        self.snapshot = {"captured_at": time.time(), "fingerprint": inv["fingerprint"], "summary": inv["summary"],
                         "tool_versions": self.env["tool_versions"], "agent_version": AGENT_VERSION,
                         "policy": self.policy.public(), "config": self.cfg,
                         "workloads": {t: benchmarks.TESTS[t]["v"] for t in self.cfg["tests"]}}
        self.workroot.mkdir(parents=True, exist_ok=True)
        os.chmod(self.workroot, 0o700)
        failures = 0
        try:
            for t in self.tests:
                why = self._abort_reason()
                if why:
                    break
                spec = benchmarks.TESTS[t["test_id"]]
                if not benchmarks.supported(t["test_id"]):
                    with self.lock:
                        t.update(status="skipped", started=time.time(), finished=time.time(), workload_v=spec["v"],
                                 error=f"not available on the {benchmarks.PLATFORM} agent")
                    state.save_partial(self.paths, self.run_id, self._snapshot_tests())
                    continue
                with self.lock:
                    t["status"], t["started"] = "running", time.time()
                p0 = _read_power(self.paths["power"])
                ctx = Ctx(self.workroot / t["test_id"].replace(".", "_"), self.cfg, bin_dir=bin_dir,
                          scratch_root=self.workroot, min_free_gb=self.policy.d["min_free_scratch_gb"],
                          host=self.facts, policy=self.policy.d, abort=self._abort_reason,
                          status_cb=lambda m, tid=t["test_id"]: setattr(self, "current_step", f"{tid}: {m}"),
                          on_spawn=self._spawned, on_exit=self._exited, deadline=self.deadline)
                status, err, res = "done", None, None
                try:
                    res = spec["fn"](ctx)
                except Cancelled as e:
                    status, err = self._abort_status or "cancelled", str(e)
                except StepTimeout as e:
                    status, err = "timeout", str(e)
                except Skipped as e:
                    status, err = "skipped", str(e)
                except (ToolError, PolicyRefused) as e:
                    status, err = "failed", str(e)
                except Exception as e:
                    status, err = "failed", f"{type(e).__name__}: {e}"
                finally:
                    shutil.rmtree(ctx.workdir, ignore_errors=True)  # disposable data, always removed
                p1 = _read_power(self.paths["power"])
                power = None
                if p0 and p1 and p1.get("energy_uj", 0) > p0.get("energy_uj", 0) and p1["ts"] > p0["ts"]:
                    power = {"source": "rapl", "avg_w": (p1["energy_uj"] - p0["energy_uj"]) / 1e6 / (p1["ts"] - p0["ts"]),
                             "domains": p1.get("domains"), "basis": "measured: CPU package+DRAM energy counters"}
                with self.lock:
                    t.update(status=status, finished=time.time(), error=err, commands=ctx.commands, notes=ctx.notes,
                             params=((res or {}).get("params") or {}) | {"duration_s": self.cfg["duration"]},
                             metrics=(res or {}).get("metrics"), series=(res or {}).get("series"),
                             tool_version=self.env["tool_versions"].get(spec["tool"]), workload_v=spec["v"], power=power)
                if status in ("failed", "timeout"):
                    failures += 1
                state.save_partial(self.paths, self.run_id, self._snapshot_tests())
                if status in ("cancelled", "interrupted") or (status == "timeout" and self._abort_status == "timeout"):
                    break
        finally:
            shutil.rmtree(self.workroot, ignore_errors=True)
        why = self._abort_reason()
        ran = [t for t in self.tests if t["status"] not in ("queued", "skipped")]
        if why:
            final = self._abort_status or "cancelled"
        elif not ran:
            final = "failed"
            why = "no test could run on this host (all skipped)" if any(t["status"] == "skipped" for t in self.tests) else "no test ran"
        else:
            final = "failed" if failures == len(ran) else ("partial" if failures else "done")
        self.result = self._final(final, why)

    def _snapshot_tests(self):
        with self.lock:
            return json.loads(json.dumps(self.tests))

    def _final(self, status, error=None):
        self.finished = time.time()
        with self.lock:
            for t in self.tests:
                if t["status"] in ("queued", "running"):
                    t["status"] = "cancelled" if status == "cancelled" else ("interrupted" if status in ("interrupted", "timeout") else "cancelled")
        return {"run_id": self.run_id, "lease": self.job["lease"], "status": status, "error": error,
                "started": self.started, "finished": self.finished, "tests": self._snapshot_tests(),
                "env": self.env, "snapshot": getattr(self, "snapshot", None)}


def interrupted_result(paths, cur, reason):
    """Build the result for a job that was running when the agent died."""
    tests = state.load_partial(paths, cur["run_id"]) or []
    for t in tests:
        if t.get("status") in ("queued", "running"):
            t["status"] = "interrupted"
    return {"run_id": cur["run_id"], "lease": cur["lease"], "status": "interrupted", "error": reason,
            "started": cur.get("started"), "finished": time.time(), "tests": tests, "env": {"agent_version": AGENT_VERSION},
            "snapshot": None}
