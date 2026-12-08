# Contributing

Thank you for helping. Bug reports, platform reports ("it works on X"), methodology critique and pull requests are all
welcome.

## Before you start

- **Bugs:** open an issue with the version, platform, what you did, what you expected and what happened. Include the
  agent log or server log excerpt, with names and addresses removed.
- **Security problems:** do not open an issue. See [SECURITY.md](SECURITY.md).
- **New benchmarks or larger features:** open an issue first. The catalogue is deliberately small, and every test needs
  a methodology, comparability rules and a safety review. A short discussion saves wasted work.

## Development setup

Linux is the primary development platform. You need Python 3.11 or newer, `gcc` and the static C library for the
memory helpers, and the benchmark tools for the integration tests.

```bash
sudo apt install python3-venv gcc libc6-dev sysbench fio stress-ng numactl openssl
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements-dev.lock
.venv/bin/python -m playwright install chromium       # only for the browser end-to-end tests
```

Run a development server with throwaway data:

```bash
BENCHLAB_DATA=$PWD/.dev-data .venv/bin/python -m benchlab.cli create-admin --stdout
BENCHLAB_DATA=$PWD/.dev-data .venv/bin/python -m benchlab.cli serve      # http://127.0.0.1:8472
```

The frontend is plain ES modules under `static/` with no build step. Reload the browser after editing.

For UI work without real machines, create a database of synthetic demonstration data and point the server at it.
The hosts, results and history are invented, derived from genuine results of one small VM and submitted through the
real API and agent protocol:

```bash
.venv/bin/python scripts/demo-data.py .demo-data --password demo-password
BENCHLAB_DATA=$PWD/.demo-data .venv/bin/python -m benchlab.cli serve
.venv/bin/python scripts/screenshots.py .demo-data demo-password docs/screenshots    # regenerate the doc screenshots
```

Optional, for agent bundles: `gcc-mingw-w64-x86-64-posix` (Windows bundle), `gcc-aarch64-linux-gnu` and
`libc6-dev-arm64-cross` (AArch64 helpers). The macOS bundle builds only on an Apple Silicon Mac
(`scripts/build-agent-macos-bundle.sh`).

## Tests

```bash
.venv/bin/python -m pytest -q                       # everything available on this machine
.venv/bin/python -m pytest -q -m "not e2e"          # skip the browser tests
.venv/bin/python -m pytest -q tests/test_parsers.py # one file
```

Tests that need a tool, a compiler or a platform skip themselves when it is missing, and pytest reports the reason.
Before opening a pull request, run the full suite on Linux with the benchmark tools installed. CI runs it too.

Some tests are **real**:

- The agent-integration and browser end-to-end tests start a server and a real agent, and run genuine short benchmarks
  (sysbench, stress-ng, OpenSSL, fio and the native memory helpers) on your machine. They load the CPU for a few seconds
  each, and the fio tests write and delete small files (a few MiB) in temporary directories and under
  `/var/tmp/benchlab-fixture/`. Run them on a machine where that is acceptable, not on a production host. If `/tmp`
  is a `tmpfs` (`df -T /tmp`), add `--basetemp=/var/tmp/benchlab-pytest`: the agent refuses to run storage tests on
  memory-backed filesystems, so those tests would otherwise end as *partial*.
- The memory-methodology tests compile and run the helpers. Their results depend on your hardware, so assertions check
  structure and plausibility rather than exact numbers.

## Guidelines

- **Safety first.** Never weaken an agent safeguard (local policy, confirmations, resource limits, TLS verification,
  catalogue-only execution) to make something easier. A change that touches them needs a test proving that the
  safeguard still holds.
- **Measured, estimated and unavailable stay distinct.** Do not fill a missing value with an estimate unless it is
  clearly labelled as one, and never use estimates in perf/W or TCO.
- **Compatibility.** The agent protocol and the on-disk policy format are compatibility surfaces: older agents must keep
  working with a newer server. Schema changes need a migration and a migration test.
- **Comparability.** If a change alters what a test measures, bump its workload version so old and new results are
  not compared silently.
- **Style.** Follow the surrounding code. Python: standard library first, small functions, docstrings that explain
  *why*. No new runtime dependency without discussion. Keep commits focused, and say what and why in the message.
- **Documentation.** Update the relevant document (and the CHANGELOG's *Unreleased* section) in the same pull request.

## AI-assisted contributions

BenchLab itself was built with substantial help from AI coding assistants, and AI-assisted contributions are welcome
under the same conditions as any other:

- **You are the author.** You must understand, and be able to explain and defend, every line you submit. "The assistant
  wrote it" is not a reason a reviewer should accept.
- **Verify, don't trust.** Run the tests. For methodology or measurement changes, show real results from real hardware,
  not numbers an assistant produced.
- **Say so.** Mention significant AI assistance in the pull request description (a `Co-authored-by` trailer or a
  sentence is enough). It helps reviewers know where to look harder.
- **Respect licences.** Do not submit generated code that reproduces third-party code under an incompatible licence.
- **No secrets or private data.** Check generated fixtures and examples for real
  hostnames, addresses and credentials.

## Licence of contributions

Contributions are accepted under the project's licence (see [LICENSE](LICENSE)). By opening a pull request you confirm
that you have the right to submit the work under that licence.
