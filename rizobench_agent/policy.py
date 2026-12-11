"""Local safety policy. The file is root-owned and only readable by the agent: the central server can see the policy
(it is reported in heartbeats) but cannot change it, and every job is checked against it before anything runs.
"""
import configparser
import ntpath
import os
import re

from benchcore import benchmarks

WINDOWS = os.name == "nt"
PROGRAMDATA = os.environ.get("ProgramData", r"C:\ProgramData")
DEFAULT_PATH = os.path.join(PROGRAMDATA, "RizoBench", "etc", "policy.conf") if WINDOWS else "/etc/rizobench-agent/policy.conf"
DEFAULT_SCRATCH = os.path.join(PROGRAMDATA, "RizoBench", "scratch") if WINDOWS else "/var/lib/rizobench-agent/scratch"
CLASSES = ("physical", "vm", "container", "standalone")

# Defaults per classification (policy generation 2, agent 2.4.0). Every class may use every logical CPU and run storage
# tests on its named scratch directories. "production" no longer removes capabilities: it means every job that saturates
# the host or writes storage test files must carry an explicit confirmation from the operator (the server asks for it and
# this agent re-checks it). An administrator can still lower any of these in the local file, and that always wins.
DEFAULTS = {
    "physical": dict(production="yes", worker_fraction="1.0", allow_saturation="yes", max_mem_mb="4096", min_free_mem_pct="25",
                     min_free_mem_mb="8192", max_storage_mb="16384", min_free_scratch_gb="20", max_load_per_cpu="0.25", max_cpu_busy_pct="15",
                     max_job_seconds="3600", allowed_categories="cpu,memory,storage"),
    "vm": dict(production="no", worker_fraction="1.0", allow_saturation="yes", max_mem_mb="4096", min_free_mem_pct="15",
               min_free_mem_mb="1024", max_storage_mb="8192", min_free_scratch_gb="8", max_load_per_cpu="0.5", max_cpu_busy_pct="30",
               max_job_seconds="3600", allowed_categories="cpu,memory,storage"),
    "container": dict(production="no", worker_fraction="1.0", allow_saturation="no", max_mem_mb="2048", min_free_mem_pct="20",
                      min_free_mem_mb="1024", max_storage_mb="4096", min_free_scratch_gb="8", max_load_per_cpu="0.5", max_cpu_busy_pct="30",
                      max_job_seconds="3600", allowed_categories="cpu,memory,storage"),
    "standalone": dict(production="no", worker_fraction="1.0", allow_saturation="yes", max_mem_mb="4096", min_free_mem_pct="15",
                       min_free_mem_mb="1024", max_storage_mb="16384", min_free_scratch_gb="8", max_load_per_cpu="0.5", max_cpu_busy_pct="30",
                       max_job_seconds="3600", allowed_categories="cpu,memory,storage"),
}

# Generation-1 defaults (agents up to 2.3.x). Kept only to recognise a policy.conf the installer wrote and nobody has
# edited since: see migrate_unmodified().
DEFAULTS_V1 = {
    "physical": dict(production="yes", worker_fraction="0.5", allow_saturation="no", max_mem_mb="4096", min_free_mem_pct="25",
                     min_free_mem_mb="8192", max_storage_mb="1024", min_free_scratch_gb="20", max_load_per_cpu="0.25", max_cpu_busy_pct="15",
                     max_job_seconds="3600", allowed_categories="cpu,memory"),
    "vm": dict(production="no", worker_fraction="1.0", allow_saturation="yes", max_mem_mb="4096", min_free_mem_pct="15",
               min_free_mem_mb="1024", max_storage_mb="2048", min_free_scratch_gb="8", max_load_per_cpu="0.5", max_cpu_busy_pct="30",
               max_job_seconds="3600", allowed_categories="cpu,memory,storage"),
    "container": dict(production="no", worker_fraction="1.0", allow_saturation="no", max_mem_mb="2048", min_free_mem_pct="20",
                      min_free_mem_mb="1024", max_storage_mb="1024", min_free_scratch_gb="8", max_load_per_cpu="0.5", max_cpu_busy_pct="30",
                      max_job_seconds="3600", allowed_categories="cpu,memory,storage"),
    "standalone": dict(production="no", worker_fraction="1.0", allow_saturation="yes", max_mem_mb="4096", min_free_mem_pct="15",
                       min_free_mem_mb="1024", max_storage_mb="2048", min_free_scratch_gb="8", max_load_per_cpu="0.5", max_cpu_busy_pct="30",
                       max_job_seconds="3600", allowed_categories="cpu,memory,storage"),
}


def windows_scratch_problem(path, drive_type, fs):
    """Why a Windows scratch path is unacceptable, or None. drive_type/fs come from GetDriveType/GetVolumeInformation.
    Storage tests write and delete files here, so it must be a local fixed NTFS/ReFS volume: never a share (results
    would measure the network), a RAM disk or removable media."""
    if path.startswith(("\\\\", "//")):
        return "UNC/network paths are not allowed"
    drive, rest = ntpath.splitdrive(path)
    if not (len(drive) == 2 and drive[1] == ":" and drive[0].isalpha()) or not rest.startswith(("\\", "/")):
        return "must be an absolute path on a drive letter (e.g. D:\\RizoBench\\scratch)"
    if drive_type != "fixed":
        return f"drive {drive} is {drive_type}; only local fixed drives are allowed"
    if fs.upper() not in ("NTFS", "REFS"):
        return f"drive {drive} is {fs}; only NTFS or ReFS volumes are allowed"
    return None


def _check_scratch(name, p):
    if WINDOWS:
        from benchcore import winplat
        rp = os.path.realpath(p)        # a junction or symlink must not lead off the local volume either
        for cand in (p, rp):
            why = windows_scratch_problem(cand, winplat.drive_type(cand), winplat.volume_fs(cand))
            if why:
                raise ValueError(f"scratch path for {name!r}: {why}")
        return rp
    if not os.path.isabs(p) or p.startswith(("/dev", "/proc", "/sys")):
        raise ValueError(f"scratch path for {name!r} must be an absolute directory path")
    return os.path.realpath(p)


def _bool(v):
    return str(v).strip().lower() in ("1", "yes", "true", "on")


class Policy:
    def __init__(self, data, scratch):
        self.d = data
        self.scratch = scratch

    @classmethod
    def load(cls, path=DEFAULT_PATH, logical=None, mem_total_kib=None):
        cp = configparser.ConfigParser(interpolation=None)
        if not cp.read(path):
            raise FileNotFoundError(f"policy file {path} is missing; re-run the installer")
        sec = cp["policy"] if cp.has_section("policy") else {}
        klass = sec.get("classification", "vm")
        if klass not in CLASSES:
            raise ValueError(f"unknown classification {klass!r} in {path}")
        base = dict(DEFAULTS[klass])
        base.update({k: v for k, v in sec.items()})
        logical = logical or os.cpu_count() or 1
        if "max_workers" in sec:
            mw = int(sec["max_workers"])
        else:
            mw = int(logical * float(base["worker_fraction"]))
        data = {
            "classification": klass,
            "production": _bool(base["production"]),
            "max_workers": max(1, min(mw, logical)),
            "allow_saturation": _bool(base["allow_saturation"]),
            "max_mem_mb": int(base["max_mem_mb"]),
            "min_free_mem_mb": int(base["min_free_mem_mb"]),
            "min_free_mem_pct": float(base["min_free_mem_pct"]),
            "max_storage_mb": int(base["max_storage_mb"]),
            "min_free_scratch_gb": float(base["min_free_scratch_gb"]),
            "max_load_per_cpu": float(base["max_load_per_cpu"]),
            "max_cpu_busy_pct": float(base["max_cpu_busy_pct"]),
            "max_job_seconds": int(base["max_job_seconds"]),
            "allowed_categories": [c.strip() for c in base["allowed_categories"].split(",") if c.strip()],
        }
        if mem_total_kib:  # percentage reserve, whichever is larger
            data["min_free_mem_mb"] = max(data["min_free_mem_mb"], int(mem_total_kib / 1024 * data["min_free_mem_pct"] / 100))
        data["policy_generation"] = 2
        scratch = {}
        if cp.has_section("scratch"):
            for name, p in cp["scratch"].items():
                if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", name):
                    raise ValueError(f"bad scratch name {name!r}")
                scratch[name] = _check_scratch(name, p)
        if "default" not in scratch:
            scratch["default"] = DEFAULT_SCRATCH
        return cls(data, scratch)

    def public(self):
        return dict(self.d, scratch=dict(self.scratch))

    def check_job(self, job, facts):
        """Validate a job specification against this host's policy. Returns the normalised config.

        Raises PolicyError (permanent refusal) or HostBusy (transient: host load/memory). Nothing about the
        request can relax a policy value: the job may only ask for less."""
        cfg = job.get("config")
        try:
            cfg = benchmarks.validate_config(cfg, ncpu_limit=self.d["max_workers"])
        except ValueError as e:
            raise PolicyError(f"invalid job specification: {e}")
        if facts.get("platform") == "macos":
            supported = set(benchmarks.platform_test_ids("macos"))
            if unsupported := set(cfg["tests"]) - supported:
                raise PolicyError(f"tests unavailable on macOS: {', '.join(sorted(unsupported))}")
            if facts.get("memory_pressure_level") not in (None, 0, 1):
                raise HostBusy("macOS memory pressure is elevated")
            if not facts.get("mem_total_kib") or not facts.get("mem_available_kib"):
                raise HostBusy("macOS memory headroom could not be verified")
        cats = {benchmarks.TESTS[t]["category"] for t in cfg["tests"]}
        bad = sorted(cats - set(self.d["allowed_categories"]))
        if bad:
            raise PolicyError(f"{', '.join(bad)} tests are not enabled on this host (allowed_categories in policy.conf)")
        if cfg["scratch"] not in self.scratch:
            raise PolicyError(f"scratch directory {cfg['scratch']!r} is not defined in this host's policy")
        if "storage" in cats and cfg["storage_mb"] > self.d["max_storage_mb"]:
            raise PolicyError(f"storage file {cfg['storage_mb']} MB exceeds the host limit of {self.d['max_storage_mb']} MB")
        logical = facts.get("logical_cpus") or os.cpu_count()
        if benchmarks.is_saturating(cfg, logical):
            if not self.d["allow_saturation"]:
                raise PolicyError("full-host saturation is not permitted by this host's local policy")
            if not job.get("confirm_saturation"):
                raise PolicyError("full-host saturation requires explicit confirmation on the job")
        if self.d["production"] and "storage" in cats and not job.get("confirm_production"):
            raise PolicyError("storage tests on a production host require explicit confirmation on the job")
        est = benchmarks.estimate_seconds(cfg)
        if est > self.d["max_job_seconds"]:
            raise PolicyError(f"estimated duration {est}s exceeds the host limit of {self.d['max_job_seconds']}s")
        if facts.get("cpu_busy_pct") is not None:      # Windows: no load average; CPU busy % over a short window
            busy = float(facts["cpu_busy_pct"])
            if busy > self.d["max_cpu_busy_pct"]:
                raise HostBusy(f"CPUs are {busy:.0f}% busy; the pre-run limit is {self.d['max_cpu_busy_pct']:.0f}%")
        else:
            load1 = (facts.get("loadavg") or os.getloadavg())[0]
            usable = facts.get("usable_cpus") or logical
            if load1 / usable > self.d["max_load_per_cpu"]:
                raise HostBusy(f"existing load {load1:.2f} on {usable} CPUs exceeds the pre-run limit of "
                               f"{self.d['max_load_per_cpu']:.2f} per CPU")
        avail_mb = (facts.get("mem_available_kib") or 0) // 1024
        if avail_mb and avail_mb - self.d["min_free_mem_mb"] < 256:
            raise HostBusy(f"only {avail_mb} MiB available; the host keeps a {self.d['min_free_mem_mb']} MiB free-memory reserve")
        return cfg


class PolicyError(Exception):
    pass


class HostBusy(Exception):
    pass


def render_default(classification, scratch=None, windows=WINDOWS, gpu=False):
    """gpu: also allow the gpu category (native GPU tests). It is never a default: the operator asks for it."""
    d = DEFAULTS[classification]
    if gpu:
        d = dict(d, allowed_categories=d["allowed_categories"] + ",gpu")
    scratch = scratch or (os.path.join(PROGRAMDATA, "RizoBench", "scratch") if windows else "/var/lib/rizobench-agent/scratch")
    owner = "Administrators-owned" if windows else "root-owned"
    restart = "Restart-Service RizoBenchAgent" if windows else "systemctl restart rizobench-agent"
    return f"""# rizobench agent local safety policy ({owner}; the central BenchLab server cannot change this file).
# Edit, then: {restart}
# Policy generation 2 (agent 2.4.0). Values here are ceilings: each job chooses its own worker count and parameters.
[policy]
classification = {classification}
# production = yes: jobs that use every logical CPU or write storage test files must be explicitly confirmed by the
# operator. It does not remove any capability; lower the values below to do that.
production = {d['production']}
# Worker ceiling for any test. Default: {float(d['worker_fraction']):.0%} of logical CPUs. Uncomment to lower it.
# max_workers = 8
allow_saturation = {d['allow_saturation']}
# Largest single allocation by a memory test, and the free memory that must remain.
max_mem_mb = {d['max_mem_mb']}
min_free_mem_mb = {d['min_free_mem_mb']}
min_free_mem_pct = {d['min_free_mem_pct']}
# Largest disposable storage test file, and the free space that must remain on the scratch filesystem.
max_storage_mb = {d['max_storage_mb']}
min_free_scratch_gb = {d['min_free_scratch_gb']}
# Refuse to start if the 1-minute load average per usable CPU is above this (Linux).
max_load_per_cpu = {d['max_load_per_cpu']}
# Refuse to start if overall CPU busy % (1 s sample) is above this (Windows, which has no load average).
max_cpu_busy_pct = {d['max_cpu_busy_pct']}
max_job_seconds = {d['max_job_seconds']}
# Remove "storage" to forbid storage tests on this host. Add "gpu" to allow the native GPU tests.
allowed_categories = {d['allowed_categories']}

[scratch]
# Named scratch directories. Storage tests create and delete disposable files only inside these: never a raw device,
# never an existing file. Add one per filesystem you want to benchmark (absolute path to a directory on a local disk),
# e.g.  vmstore = /mnt/vmstore/rizobench-scratch   then re-run the installer (or systemctl restart rizobench-agent).
# Windows: local fixed NTFS/ReFS drives only (no shares, RAM disks or removable media).
default = {scratch}
"""


def render_default_v1(classification, scratch=None, windows=WINDOWS):
    """The exact text agents up to 2.3.x wrote as the default policy (used only to recognise an unedited file)."""
    d = DEFAULTS_V1[classification]
    scratch = scratch or (os.path.join(PROGRAMDATA, "RizoBench", "scratch") if windows else "/var/lib/rizobench-agent/scratch")
    owner = "Administrators-owned" if windows else "root-owned"
    restart = "Restart-Service RizoBenchAgent" if windows else "systemctl restart rizobench-agent"
    return f"""# rizobench agent local safety policy ({owner}; the central BenchLab server cannot change this file).
# Edit, then: {restart}
[policy]
classification = {classification}
# production = yes: saturation needs allow_saturation = yes here AND confirmation on the job.
production = {d['production']}
# Worker ceiling for any test. Default: {float(d['worker_fraction']):.0%} of logical CPUs.
# max_workers = 8
allow_saturation = {d['allow_saturation']}
# Largest single allocation by a memory test, and the free memory that must remain.
max_mem_mb = {d['max_mem_mb']}
min_free_mem_mb = {d['min_free_mem_mb']}
min_free_mem_pct = {d['min_free_mem_pct']}
max_storage_mb = {d['max_storage_mb']}
min_free_scratch_gb = {d['min_free_scratch_gb']}
# Refuse to start if the 1-minute load average per usable CPU is above this (Linux).
max_load_per_cpu = {d['max_load_per_cpu']}
# Refuse to start if overall CPU busy % (1 s sample) is above this (Windows, which has no load average).
max_cpu_busy_pct = {d['max_cpu_busy_pct']}
max_job_seconds = {d['max_job_seconds']}
allowed_categories = {d['allowed_categories']}

[scratch]
# Named scratch directories. Storage tests create and delete disposable files only inside these.
# Windows: local fixed NTFS/ReFS drives only (no shares, RAM disks or removable media).
default = {scratch}
"""


def migrate_unmodified(path, windows=WINDOWS):
    """Upgrade a policy.conf that is byte-for-byte the generation-1 default for its class to the generation-2 default.

    Returns (classification, backup_path) when replaced, or None when the file was edited by an administrator (it is
    then left untouched: local decisions always win) or is already current. The old file is kept beside it."""
    try:
        text = open(path, encoding="utf-8").read()
    except FileNotFoundError:
        return None
    for klass in CLASSES:
        if text != render_default_v1(klass, None, windows):
            continue
        backup = f"{path}.gen1"
        with open(backup, "w", encoding="utf-8") as f:
            f.write(text)
        tmp = f"{path}.new"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(render_default(klass, None, windows))
        st = os.stat(path)
        os.chmod(tmp, st.st_mode & 0o7777)
        if hasattr(os, "chown"):
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
                os.chown(backup, st.st_uid, st.st_gid)
            except PermissionError:
                pass
        os.chmod(backup, st.st_mode & 0o7777)
        os.replace(tmp, path)
        return klass, backup
    return None
