"""Benchmark output parsers against real captured tool output."""
from pathlib import Path

import pytest

from benchcore import benchmarks as b
from benchcore.runner import ToolError

FX = Path(__file__).parent / "fixtures"
rd = lambda n: (FX / n).read_text()


def test_sysbench_cpu():
    r = b.parse_sysbench_cpu(rd("sysbench_cpu.txt"))
    assert r["eps"] == pytest.approx(776.60)
    assert r["lat_avg_ms"] > 0 and r["lat_p95_ms"] >= r["lat_avg_ms"] * 0.5


def test_sysbench_mem():
    r = b.parse_sysbench_mem(rd("sysbench_mem.txt"))
    assert r["mib_s"] == pytest.approx(41475.82)
    assert r["ops_s"] > 0


@pytest.mark.parametrize("rate", ["    0.00", "    1.00", "  461.61", " 9999.99", "10000.00", "999999.99"])
def test_sysbench_memory_operation_rate_padding(rate):
    # Sysbench's memory report uses %8.2f for operations/s, padded below 10000.
    output = f"Total operations: 463 ({rate} per second)\n463.00 MiB transferred (461.61 MiB/sec)\n"
    parsed = b.parse_sysbench_mem(output)
    assert parsed["mib_s"] == pytest.approx(461.61)
    assert parsed["ops_s"] == pytest.approx(float(rate))


def test_sysbench_memory_missing_operation_rate_still_fails():
    with pytest.raises(ToolError, match="ops/s"):
        b.parse_sysbench_mem("Total operations: 463 (  invalid per second)\n463.00 MiB transferred (461.61 MiB/sec)\n")


def test_stress_ng_zlib():
    r = b.parse_stress_ng(rd("stress_ng_zlib.txt"), "zlib")
    assert r["bogo_ops"] == 50 and r["ops_s"] == pytest.approx(23.05)
    assert r["real_s"] == pytest.approx(2.17)


def test_stress_ng_wrong_stressor_fails():
    with pytest.raises(ToolError):
        b.parse_stress_ng(rd("stress_ng_zlib.txt"), "cpu")


def test_openssl_speed_units():
    r = b.parse_openssl_speed(rd("openssl_sha256.txt"))
    assert "sha256" in r
    assert 50 < r["sha256"] < 20000  # MB/s decimal, sane for any x86 core


def test_openssl_synthetic_case_and_scale():
    out = "type 8192 bytes\nAES-256-GCM    2000000.00k\n"
    assert b.parse_openssl_speed(out) == {"aes-256-gcm": 2000.0}


def test_fio_json():
    r = b.parse_fio(rd("fio_randrw.json"))
    assert set(r) == {"read", "write"}
    for d in r.values():
        assert d["iops"] > 0 and d["mib_s"] > 0 and d["p99_us"] >= d["p50_us"] > 0


def test_fio_with_preamble_noise():
    r = b.parse_fio("fio: note\n" + rd("fio_randrw.json"))
    assert "read" in r


def test_fio_garbage():
    with pytest.raises(ToolError):
        b.parse_fio("no json here")


def test_memlat():
    pts = b.parse_memlat(rd("memlat.txt"))
    assert [p["size_kb"] for p in pts] == [32, 4096]
    assert pts[0]["ns"] < pts[1]["ns"]  # L1 faster than L3/DRAM


def test_parse_failures_raise():
    with pytest.raises(ToolError):
        b.parse_sysbench_cpu("nothing")
    with pytest.raises(ToolError):
        b.parse_sysbench_mem("nothing")
    with pytest.raises(ToolError):
        b.parse_openssl_speed("nothing")


MEMBW = "\n".join('{"kernel":"%s","mb_s":%s,"best_s":0.1,"avg_s":0.11,"max_s":0.12,"array_mib":64,"threads":4,"reps":5}' % (k, v)
                  for k, v in (("copy", 50000), ("scale", 49000), ("add", 55000), ("triad", 54000), ("read", 70000), ("write", 30000)))


def test_membw_parses_every_kernel():
    r = b.parse_membw("membw: noise\n" + MEMBW)
    assert set(r) == {"copy", "scale", "add", "triad", "read", "write"} and r["triad"]["mb_s"] == 54000


def test_membw_incomplete_is_an_error():
    with pytest.raises(ToolError):
        b.parse_membw(MEMBW.split("\n")[0])


def test_latency_plateaus_are_inferred_and_labelled():
    pts = [{"x": x, "ns": ns} for x, ns in ((16, 1.2), (32, 1.25), (64, 4.0), (256, 4.2), (4096, 14), (16384, 15), (262144, 90))]
    a = b.analyse_latency(pts)
    assert [p["from_kb"] for p in a["plateaus"]] == [16, 64, 4096, 262144]
    assert "inferred" in a["method"]
    assert b.analyse_latency(pts[:2])["plateaus"] == []
