"""Procurement maths. Never fabricates scores or power: no linked run => no performance figures; perf/W only from
measured whole-system power (wall meter or iDRAC/Redfish). RAPL is labelled CPU-package-only and reported separately."""
from . import db

SCORE_KEYS = {"cpu_multi": ("cpu.int_multi", "eps", "sysbench events/s (all threads)"),
              "cpu_single": ("cpu.int_single", "eps", "sysbench events/s (1 thread)"),
              "mem_triad": ("mem.stream", "triad_mbs", "triad MB/s (STREAM-style)")}


def run_score(run_id, key="cpu_multi"):
    tid, mkey, label = SCORE_KEYS[key]
    row = db.one("SELECT metrics FROM run_tests WHERE run_id=? AND test_id=? AND status='done'", (run_id, tid))
    if not row:
        return None
    for m in db.jl(row["metrics"], []) or []:
        if m["key"] == mkey:
            return m["value"]
    return None


def run_power(run_id):
    """Best available measured power for a run: {'watts', 'kind', 'source', 'basis'} or None."""
    r = db.one("SELECT power FROM runs WHERE id=?", (run_id,))
    p = db.jl(r["power"], {}) if r else {}
    if not isinstance(p, dict):
        return None
    for src in ("wall", "redfish"):
        if p.get(src) and p[src].get("load_w"):
            return {"watts": p[src]["load_w"], "idle_w": p[src].get("idle_w"), "kind": "measured", "source": src,
                    "basis": p[src].get("basis") or src}
        if p.get(src) and p[src].get("avg_w"):
            return {"watts": p[src]["avg_w"], "kind": "measured", "source": src, "basis": p[src].get("basis") or src}
    if p.get("rapl"):
        return {"watts": p["rapl"]["avg_w"], "kind": "measured-partial", "source": "rapl", "basis": p["rapl"].get("basis")}
    return None


def ownership(price, watts, kwh_price, hours_per_year, years=(1, 3, 5)):
    annual_kwh = watts / 1000.0 * hours_per_year if watts is not None else None
    annual_cost = annual_kwh * kwh_price if annual_kwh is not None else None
    tco = {str(y): (price + annual_cost * y if annual_cost is not None else None) for y in years}
    return {"annual_kwh": annual_kwh, "annual_cost_gbp": annual_cost, "tco_gbp": tco}


def evaluate(cand, kwh_price, hours_per_year, years=(1, 3, 5)):
    watts, kind = cand.get("watts"), cand.get("watts_kind") if cand.get("watts") is not None else None
    run_pw = run_power(cand["run_id"]) if cand.get("run_id") else None
    power_source = "entered" if watts is not None else None
    if watts is None and run_pw and run_pw["kind"] == "measured":
        watts, kind, power_source = run_pw["watts"], "measured", run_pw["source"]
    o = ownership(cand["price_gbp"], watts, kwh_price, hours_per_year, years)
    score = run_score(cand["run_id"]) if cand.get("run_id") else None
    measured_power = watts is not None and kind == "measured"
    o.update({
        "score": score, "score_label": SCORE_KEYS["cpu_multi"][2] if score is not None else None,
        "score_basis": "measured" if score is not None else "no benchmark data",
        "single_score": run_score(cand["run_id"], "cpu_single") if cand.get("run_id") else None,
        "triad_mbs": run_score(cand["run_id"], "mem_triad") if cand.get("run_id") else None,
        "perf_per_gbp": score / cand["price_gbp"] if score is not None and cand["price_gbp"] > 0 else None,
        "perf_per_watt": score / watts if score is not None and measured_power and watts > 0 else None,
        "perf_per_watt_note": None if (score is None or measured_power) else
            ("estimated power only: perf/W withheld" if watts is not None else "no power figure"),
        "power_watts": watts, "power_basis": kind or "none", "power_source": power_source,
        "rapl_watts": run_pw["watts"] if run_pw and run_pw["source"] == "rapl" else None,
        "cpu_perf_per_watt_rapl": score / run_pw["watts"] if score is not None and run_pw and run_pw["source"] == "rapl" and run_pw["watts"] > 0 else None,
        "perf_per_gbp_tco": None})
    t3 = o["tco_gbp"].get("3")
    if score is not None and t3:
        o["perf_per_gbp_tco"] = score / t3
    return o
