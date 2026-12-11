import csv
import io
import shutil
import subprocess
from pathlib import Path

import pytest

from benchlab import analysis

ROOT = Path(__file__).resolve().parent.parent


def test_csv_escapes_formula_strings_but_keeps_numbers():
    values = ["=1+1", "+1+1", "-1+1", "@x", "\tx", "\rx", -1, 1.5]
    row = list(csv.reader(io.StringIO(analysis.to_csv([values]))))[1]
    assert row == ["'=1+1", "'+1+1", "'-1+1", "'@x", "'\tx", "'\rx", "-1", "1.5"]


def test_browser_comparison_reports_environment():
    def run(rid, browser, renderer, software):
        test = {"test_id": "web.render.throughput", "workload_v": 1, "params": {}, "tool_version": "1"}
        return {"id": rid, "host_id": 1, "host": "h", "host_display": "h", "host_class": "physical", "config": {},
                "env": {"browser": {"browser": browser, "webgl": {"renderer": renderer}, "software_rendering": software}},
                "tests_by_id": {test["test_id"]: test}}
    a = run(1, "Chrome 1", "GPU", False)
    b = run(2, "Firefox 2", "SwiftShader", True)
    ok, reasons, context = analysis.comparability(a, b, "web.render.throughput")
    assert not ok and any("browser differs" in r for r in reasons)
    assert any("run #2 used software" in c for c in context)
    assert any("renderer differs" in c for c in context)
    b["env"]["browser"]["browser"] = "Chrome 1"
    assert not analysis.comparability(a, b, "web.render.throughput")[0]

    for r, size in ((a, 16), (b, 64)):
        r["tests_by_id"]["gpu.memory"] = {"test_id": "gpu.memory", "params": {"array_bytes": size << 20}, "tool_version": "1"}
    ok, reasons, _ = analysis.comparability(a, b, "gpu.memory")
    assert not ok and any("array bytes" in reason for reason in reasons)


@pytest.mark.skipif(not shutil.which('node'), reason='node is needed for JavaScript checks')
def test_browser_frame_interruptions_and_csv():
    script = r'''
import fs from 'node:fs';
const source = fs.readFileSync('static/js/lib/webbench.js', 'utf8') + '\nexport {frame};';
const {frame} = await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));
class Document extends EventTarget { visibilityState = 'visible'; }
globalThis.document = new Document();
globalThis.requestAnimationFrame = () => 1;
globalThis.cancelAnimationFrame = () => {};
let pending = frame(new AbortController().signal);
document.visibilityState = 'hidden'; document.dispatchEvent(new Event('visibilitychange'));
try { await pending; throw new Error('hidden did not reject'); } catch (e) { if (!e.message.includes('tab must stay visible')) throw e; }
document.visibilityState = 'visible';
const ac = new AbortController(); pending = frame(ac.signal); ac.abort();
try { await pending; throw new Error('abort did not reject'); } catch (e) { if (e.name !== 'AbortError') throw e; }
const dom = await import('data:text/javascript;base64,' + Buffer.from(fs.readFileSync('static/js/lib/dom.js')).toString('base64'));
if (dom.csv([['=1+1', '+1+1', '-1+1', -1]]) !== "'=1+1,'+1+1,'-1+1,-1\n") throw new Error('unsafe CSV');
'''
    subprocess.run(['node', '--input-type=module', '-e', script], cwd=ROOT, check=True, timeout=15)
