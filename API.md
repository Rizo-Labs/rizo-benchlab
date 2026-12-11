# HTTP API

BenchLab has three HTTP surfaces: the **admin API** used by the web interface, the **agent API** used by enrolled agents,
and **public downloads** for installers and bundles. All are served by the application behind your TLS proxy, and all
reject clients outside `BENCHLAB_ALLOW` with 403. The client address is taken from `X-Forwarded-For` only when the
direct peer is in `BENCHLAB_TRUSTED_PROXIES`.

The admin API is the interface the bundled UI uses, and it is not yet a versioned public API. Field names may change
between minor releases. The CHANGELOG records changes. The agent API is versioned (`/api/agent/v1`) and kept compatible
with older agents.

## Admin API (`/api`)

- **Authentication:** `POST /api/auth/login {username, password}` sets the `bl_session` cookie (HttpOnly,
  SameSite=Strict, Secure when `BENCHLAB_COOKIE_SECURE=1`). Sessions are stored hashed on the server and expire after
  `BENCHLAB_SESSION_HOURS`. Repeated failures are throttled (429).
- **CSRF:** every mutating request (`POST`, `PUT`, `DELETE`) except `/api/auth/login` must carry the header
  `X-Requested-With: benchlab`. Login takes a JSON body only, which a browser cannot send cross-site without a CORS
  preflight that the server never grants.
  Without it the server answers 403 `missing CSRF header`.
- **Format:** JSON request and response bodies. Validation errors are 422 with FastAPI's `detail` list. Bodies larger than
  `BENCHLAB_MAX_BODY_BYTES` get 413.

Scripting example:

```bash
B=https://benchlab.example.internal
curl -fsS --cacert ca.pem -c jar -H 'X-Requested-With: benchlab' -H 'Content-Type: application/json' \
     -d '{"username":"admin","password":"…"}' $B/api/auth/login
curl -fsS --cacert ca.pem -b jar $B/api/hosts | jq '.[] | {id, name, state}'
curl -fsS --cacert ca.pem -b jar -H 'X-Requested-With: benchlab' -H 'Content-Type: application/json' \
     -d '{"name":"web01","classification":"vm","minutes":15}' $B/api/enroll-tokens | jq -r .command
```

For most automation the server CLI is simpler (`benchlab run`, `status`, `cancel`, `enroll-command`, `backup`). It applies
the same validation and records actions in the audit log as `cli:<user>` (the invoking `sudo` user on a native server; `cli:local` in the
container, which has no login user).

### Health

| Method | Path | Purpose |
|---|---|---|
| GET, HEAD | `/healthz` | Plain `ok` when the database answers, else 503. Unauthenticated; meant for proxy and container health checks. |
| GET | `/api/health` | `{status, version, schema, agents, bundle, bundle_macos, setup_required}`. Unauthenticated. `setup_required` is true until the first administrator exists. |

### Accounts

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/auth/login` · `/api/auth/logout` · `/api/auth/password` | Sign in (`{"username", "password"}`), sign out, change your password (`{"current", "new"}`) |
| GET | `/api/auth/me` | Current user |

### Hosts and enrolment

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/hosts[?include_removed=true]` | Hosts with state and `limits`: detected topology, permitted `max_workers`, `limited_by`, `storage_blocked_by`, thread `presets`, `scratch_targets` |
| GET | `/api/hosts/{id}` | Adds inventory, policy, change history, guests and recent runs |
| PUT | `/api/hosts/{id}` | Display name, classification, site, group, physical parent, notes, server-side caps, Redfish key |
| POST | `/api/hosts/{id}/disable` · `enable` · `rotate` · `revoke` · `restore` | Lifecycle (see [AGENTS.md](AGENTS.md#host-lifecycle)) |
| DELETE | `/api/hosts/{id}` | Soft delete: hidden and revoked, history kept |
| POST | `/api/enroll-tokens {name, classification, platform, minutes, site, group, parent_id, host_id, system_trust}` | Issue a single-use token. Returns `command` (the install command, shown once), `upgrade_command` and `uninstall_command`. `host_id` re-enrols an existing record. |
| GET | `/api/enroll-tokens` | Recent tokens and their state (never the secret) |
| DELETE | `/api/enroll-tokens/{id}` | Revoke an unused token |
| GET | `/api/agent-admin` | Bundle manifests, a short CA identifier (`ca_fingerprint`: the first 16 hex digits of the SHA-256 of the CA PEM file, not the certificate's DER fingerprint), outdated agents with upgrade commands, timing settings, audit log |
| GET | `/api/inventory?host_id=` | A host's inventory with per-fact provenance |

### Benchmarks and runs

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/benchmarks` | Test catalogue: `tests` (what an agent can run), `browser_tests` (the `web.*` tests, never sent to an agent), parameter `limits` (including `gpu_device`, −1 = automatic), platform support |
| POST | `/api/browser-runs {host_id \| device_name, label, duration, power_preference, env, tests[]}` | Store rendering results measured by the GPU page in the signed-in user's browser. `tests` holds `web.*` results only, validated and size-limited like agent results. `device_name` finds or creates a *browser only* device. The server recomputes the software-rendering verdict from `env.webgl.renderer`. → `{id, host_id, host_created, status, software_rendering}`; the run has `source: "browser"` |
| GET · PUT · DELETE | `/api/profiles` · `/api/profiles` · `/api/profiles/{name}` | Profiles. The built-in ones are read-only. |
| POST | `/api/estimate {config, host_ids, thread_preset, confirm_saturation, confirm_production}` | Per-host validation and duration estimate, resolved threads, storage target, `needs_production_confirm`. Never queues anything. |
| POST | `/api/runs {profile, overrides, host_ids, group, mode, max_parallel, confirm_saturation, confirm_production, thread_preset, label}` | Create a campaign, all or nothing → `{id, ids, campaign_id}`. `mode` is `sequential` or `parallel`. |
| GET | `/api/runs[?host_id&status&limit]` · `/api/runs/{id}` · `/api/campaigns` | History. The detail view includes commands, parameters, tool versions, series and the hardware snapshot. |
| POST | `/api/runs/{id}/cancel` | Cancel a queued or running run |
| DELETE | `/api/runs/{id}` | Delete a finished run |
| PUT | `/api/runs/{id}/power {load_w, idle_w, notes}` | Record a wall-meter reading (basis: measured) |
| PUT | `/api/runs/{id}/annotation {dimms, channels, mt_s, source, notes, clear}` | Annotate the memory configuration used to judge plausibility. Measured values are never changed. |

### Analysis and procurement

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/compare/overview?ids=` (or `?groups=1+2,3`) | Fixed metric rows per column, with the source run, `comparable` and `reasons`. The first column is the baseline. At most 8 columns and 16 runs. |
| GET | `/api/compare?ids=` · `/api/compare/report?ids=` | All aligned metrics with per-run comparability · Markdown report |
| GET | `/api/export?ids=&format=csv\|json` | Full export. CSV cells are neutralised against formula injection. |
| GET | `/api/regressions` · `/api/dashboard` · `/api/activity` · `/api/system` | Overview data |
| GET · POST · PUT · DELETE | `/api/candidates[/{id}]` | Procurement candidates. Amount fields named `*_gbp` hold amounts in the configured currency. |
| POST | `/api/candidates/preview` | Compute the value metrics for a candidate without saving it |
| GET · PUT | `/api/settings` | Procurement assumptions: `currency`, `kwh_price`, `hours_per_year` |

## Agent API (`/api/agent/v1`)

Every request except enrolment is signed:

```
Authorization: RB1 <agent_id>:<unix_ts>:<nonce>:<hex hmac-sha256>
```

The MAC covers the method, the path and the SHA-256 of the body, and uses the agent's secret. The server accepts
timestamps within ±300 s and each nonce only once. Errors carry a machine-readable `code` (`revoked`, `clock_skew`,
`replay`, …) that the agent acts on.

| Path | Purpose |
|---|---|
| `POST /enroll {token, hostname, inventory, policy, machine_hash}` | Unsigned. Exchanges a single-use token for `{agent_id, secret, host_id}`. Rate-limited. |
| `POST /poll {status, wait}` | Heartbeat and long-poll (up to `BENCHLAB_POLL_MAX_WAIT_S`). Returns at most one job `{run_id, lease, config, …}`, a pending credential rotation, or `revoked`. |
| `POST /inventory` | Updated inventory and policy. Changes to the hardware fingerprint are recorded. |
| `POST /jobs/{id}/progress {lease, tests, current_step}` | Renews the lease. The response says whether to cancel. |
| `POST /jobs/{id}/result {lease, status, tests, env, snapshot}` | Idempotent, size-bounded and validated. Late results are kept, with an explanation. |

## Public downloads (`/agent`)

Unauthenticated, but subject to the client allow-list. Agents verify every bundle against the manifest's SHA-256.

| Path | Contents |
|---|---|
| `/agent/install.sh`, `/agent/uninstall.sh` | Linux installer (templated with the bundle checksum and server URL) and uninstaller |
| `/agent/bundle/<file>` | The current Linux and Windows bundles named in the manifests |
| `/agent/install.ps1`, `/agent/manifest-win64.json` | Windows installer and manifest |
| `/agent/macos/install.sh`, `/agent/macos/manifest.json`, `/agent/macos/bundles/<file>` | macOS installer, manifest and bundle |
