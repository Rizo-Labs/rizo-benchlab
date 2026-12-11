# Security

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's **Report a vulnerability** button on this repository's
Security tab (private vulnerability reporting). Do not open a public issue for a security problem. Include the version,
the affected component (server, agent, installer, container) and steps to reproduce.

You should receive an acknowledgement within 7 days. Fixes are released as patch versions and credited in the
CHANGELOG unless you prefer otherwise. Only the latest release receives security fixes during the beta.

## Threat model

BenchLab runs real workloads on machines you care about, so its design assumes the **server may be compromised** and
limits what that can do to an enrolled machine:

| Asset | Protection |
|---|---|
| Enrolled machines | Agents accept no inbound connections. Jobs are limited to a fixed built-in catalogue with bounded parameters, and the agent builds every command line itself: there is no remote shell, script upload or arbitrary path. Each job is re-checked against a root-owned local policy that the server cannot change, and benchmarks run as an unprivileged account in a killable process group or Job Object. Storage tests only create and delete temporary files inside the policy's scratch directories. Agents are never upgraded remotely. |
| Agent credentials | Per-agent secrets derived from the server's master key (HMAC), delivered once over pinned TLS, stored mode 0600 (or ACL-restricted on Windows). Requests are HMAC-signed with a ±300 s window and single-use nonces. Credentials can be rotated and revoked; revocation stops the agent. |
| Enrolment | Single-use tokens with short expiry (default 15 minutes in the UI), stored hashed, rate-limited, revocable. Install commands embed the CA certificate so TLS is verified from the first request; there is no "insecure" mode. Bundles are verified by SHA-256 against a manifest fetched over that pinned connection. |
| Web interface | argon2id password hashes; server-side hashed sessions; HttpOnly, SameSite=Strict cookies (Secure with HSTS when `BENCHLAB_COOKIE_SECURE=1`); CSRF header on every state-changing request except login (a JSON body, which a cross-site form cannot send without a CORS preflight); login throttling; a Content-Security-Policy that allows scripts only from the server itself (inline styles are permitted), `X-Frame-Options: DENY`, `nosniff`, no referrer. No default or hardcoded credentials: the first administrator's password is generated and shown once. |
| Network exposure | Client allow-list (`BENCHLAB_ALLOW`) on every route; `X-Forwarded-For` believed only from configured proxies; request size limits. The application speaks plain HTTP on loopback or an internal network and expects a TLS proxy in front. |
| Server data | SQLite database and `master.key` in a data directory owned by the service account. The container runs as uid 10001 with a read-only root filesystem, all capabilities dropped and `no-new-privileges`; only the TLS proxy publishes ports. The native systemd unit uses `ProtectSystem=strict`, `NoNewPrivileges`, a private `/tmp` and related hardening. |
| BMC credentials (optional) | Redfish is read-only (HTTP GET), TLS-verified, and passwords are read from files referenced by a 0600 `redfish.json`. |

### Browser-reported results and GPU access

- **Rendering results come from a browser, not an agent.** The GPU page measures in the signed-in user's browser and
  posts the figures to the server. They are validated for shape and size, and the software-rendering verdict is
  recomputed by the server, but the figures themselves are as trustworthy as the user who submitted them, like a
  wall-meter reading. They are labelled *browser* wherever they appear. A browser-only device can never be sent a job.
- **`--gpu` widens the Linux agent's sandbox on that host.** Without it the agent's unit sees no devices at all. With
  it the agent may open the DRM and NVIDIA character devices and joins the `render` and `video` groups, which is what
  any local process using the GPU needs. Benchmark kernels are fixed in the helper; the server cannot send GPU code.
  The OpenCL driver then runs inside the agent's unprivileged account. Enable it only on hosts whose GPU you intend
  to benchmark.

### What BenchLab does not protect against

- **A malicious administrator.** Administrators can schedule any catalogue test that a host's local policy allows,
  including saturating ones (with confirmation). Give administrator accounts only to people you would trust with that.
  There are no per-user roles in 2.7.0.
- **A compromised enrolled machine** can submit false results for itself, and can read its own credential. It cannot
  impersonate other agents.
- **Resource effects of benchmarks.** Benchmarks are meant to load a machine. Local policy limits and production
  confirmation reduce the risk; they do not make benchmarking a production machine free of impact.
- **Exposure to the internet.** BenchLab is designed for private networks. If you publish it, keep the allow-list
  tight, use a public certificate, and put authentication in front of it at the proxy if you can.
- **Supply chain of distribution packages.** Agents install `sysbench`, `fio`, `stress-ng` and `numactl` from the host's
  configured package repositories and trust them.

## Operational guidance

- Back up `master.key` with the database and treat it as a secret: anyone holding it can derive every agent credential.
- Protect the Compose `caddy-data` volume: it contains the internal CA's private key. For a native install, keep the CA
  key from `deploy/make-local-ca.sh` offline.
- Delete `ADMIN-HANDOVER.txt` after first sign-in if you did not use `--stdout`, and change the generated password.
- Review `policy.conf` on each host before its first run, especially on production machines.
- Revoke hosts you retire. Removing a host in the UI also revokes it.

## Verifying releases

Each release publishes SHA-256 checksums for every artefact and a Software Bill of Materials (SPDX) for the container
image and the Python environment. Container images are referenced by digest in the release notes.
