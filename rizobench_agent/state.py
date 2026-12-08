"""Agent-local durable state: atomic JSON files under the state directory (never world-readable)."""
import json
import os
import threading
from pathlib import Path

_lock = threading.Lock()


def _atomic_write(path, data, mode=0o600):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _read(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def load(paths):
    return _read(paths["state"], {})


def update(paths, fn):
    with _lock:
        s = load(paths)
        fn(s)
        _atomic_write(paths["state"], s)
        return s


def save_partial(paths, run_id, tests):
    _atomic_write(Path(paths["spool"]) / f"partial-{int(run_id)}.json", tests)


def load_partial(paths, run_id):
    return _read(Path(paths["spool"]) / f"partial-{int(run_id)}.json", None)


def spool_result(paths, result):
    _atomic_write(Path(paths["spool"]) / f"result-{int(result['run_id'])}.json", result)


def pending_results(paths):
    out = []
    for p in sorted(Path(paths["spool"]).glob("result-*.json")):
        r = _read(p, None)
        if r:
            out.append((p, r))
    return out


def clear_job(paths, run_id):
    for name in (f"result-{int(run_id)}.json", f"partial-{int(run_id)}.json"):
        try:
            (Path(paths["spool"]) / name).unlink()
        except FileNotFoundError:
            pass
