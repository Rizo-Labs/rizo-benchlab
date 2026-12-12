# Configuration

The server is configured entirely through environment variables. Compose sets them in `compose.yaml` and `.env`. A
native install reads `/etc/rizobench/benchlab.env`. No setting holds a secret: the agent master key is generated on first
start in `BENCHLAB_SECRETS_DIR/master.key`, and passwords are stored only as argon2id hashes in the database.

Restart the server after changing a setting (`docker compose up -d`, or `sudo systemctl restart benchlab`).

## Server settings

### Paths

| Variable | Default | Meaning |
|---|---|---|
| `BENCHLAB_DATA` | `~/benchlab-data` (`/data` in the container, `/var/lib/benchlab` native) | Database (`benchlab.db`), `ADMIN-HANDOVER.txt` |
| `BENCHLAB_BACKUP_DIR` | `$BENCHLAB_DATA/backups` | Online backups (`benchlab backup`) and pre-migration backups |
| `BENCHLAB_SECRETS_DIR` | `$BENCHLAB_DATA/secrets` | `master.key` (generated, mode 0600) and the optional `redfish.json` |
| `BENCHLAB_BUNDLE_DIR` | `$BENCHLAB_DATA/agent-bundle` | Published agent bundles and manifests (`macos/` subdirectory for macOS) |

### Network and TLS

| Variable | Default | Meaning |
|---|---|---|
| `BENCHLAB_HOST` | `127.0.0.1` (`0.0.0.0` in the container) | Listen address. The server speaks plain HTTP, so keep it behind a TLS proxy. |
| `BENCHLAB_PORT` | `8472` | Listen port |
| `BENCHLAB_PUBLIC_URL` | `http://HOST:PORT` | The **https://** URL that agents and browsers use. It is embedded in install and upgrade commands, and must reach the TLS proxy. |
| `BENCHLAB_AGENT_CA_FILE` | empty (`/trust/ca.pem` in Compose) | PEM certificate of the CA that issued the proxy's certificate. It is embedded in install commands so agents verify TLS from the first request. A file containing a private key is ignored. With no CA configured, enrolment requires "target already trusts the CA". macOS enrolment always needs a CA. |
| `BENCHLAB_ALLOW` | `127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16` (Compose adds `fc00::/7`) | Client networks (CIDR, comma-separated) allowed to reach the application at all: browsers **and** agents. Others get 403. Defence in depth behind your firewall. |
| `BENCHLAB_TRUSTED_PROXIES` | empty (the Caddy container in Compose) | Proxies whose `X-Forwarded-For` is believed for the allow-list and login rate limits. The rightmost address not added by a trusted proxy is the client. |
| `BENCHLAB_COOKIE_SECURE` | `0` (`1` in Compose and native installs) | Mark the session cookie `Secure` and send HSTS. Set it to `1` whenever users connect over HTTPS. |

### Sessions and enrolment

| Variable | Default | Meaning |
|---|---|---|
| `BENCHLAB_SESSION_HOURS` | `12` | Session lifetime. Sessions are stored server-side and hashed. |
| `BENCHLAB_TOKEN_MINUTES` | `30` | Default validity of an enrolment token from the CLI. The UI offers 15 minutes to 24 hours. |

### Scheduling

| Variable | Default | Meaning |
|---|---|---|
| `BENCHLAB_OFFLINE_AFTER_S` | `90` | A host with no heartbeat for this long shows as offline |
| `BENCHLAB_LEASE_S` | `90` | Job lease; agents renew it with progress reports |
| `BENCHLAB_AGENT_GRACE_S` | `120` | Extra time before a lost lease interrupts a run, and the reconnection window after a server restart |
| `BENCHLAB_DISPATCH_ACK_S` | `60` | A dispatched job the agent never acknowledges is interrupted after this long |
| `BENCHLAB_QUEUE_UNAVAILABLE_S` | `1800` | A queued run whose host stays offline, disabled or revoked is marked *unavailable* after this long |
| `BENCHLAB_POLL_MAX_WAIT_S` | `25` | Longest idle long-poll. Keep proxy read timeouts above this (60 s is safe). |
| `BENCHLAB_MAX_ACTIVE_RUNS` | `200` | Upper bound on queued plus running runs |
| `BENCHLAB_MAX_BODY_BYTES` | `4194304` | Largest accepted request body (agent results are validated and size-limited separately) |

### Procurement defaults

| Variable | Default | Meaning |
|---|---|---|
| `BENCHLAB_CURRENCY` | `GBP` | ISO 4217 currency for prices and costs until an administrator chooses one under Procurement → Assumptions. Amounts are shown as entered and never converted. |
| `BENCHLAB_DEFAULT_KWH_PRICE` | `0.28` | Electricity price per kWh until set under Procurement → Assumptions |

The procurement assumptions (currency, electricity price, running hours per year) are stored in the database and apply
to every candidate. API field names for amounts end in `_gbp` for historical reasons. They hold amounts in the
configured currency.

## Compose-only settings (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `BENCHLAB_HOSTNAME` | (required) | Resolvable hostname in the certificate and the default public URL. Use a DNS name for internal TLS so clients send SNI. |
| `BENCHLAB_TLS` | `internal` | `internal`, `/certs/<cert> /certs/<key>`, or an e-mail address for ACME |
| `BENCHLAB_HTTPS_PORT` / `BENCHLAB_HTTP_PORT` | `443` / `80` | Published ports |
| `BENCHLAB_IMAGE` | the release image | Image to run |
| `BENCHLAB_CADDY_IMAGE` | Caddy pinned by digest | TLS proxy image; set it to a loaded tag on hosts without registry access (INSTALLATION.md) |
| `BENCHLAB_SUBNET`, `BENCHLAB_PROXY_ADDRESS`, `BENCHLAB_APP_ADDRESS` | `172.31.250.0/24`, `.2`, `.3` | Internal network; change all three together |
| `BENCHLAB_SEED_BUNDLES` | `1` | Set to `0` to stop the container publishing its built-in agent bundles (you manage `/data/agent-bundle` yourself) |

## Power measurement

Power is optional. Without it, perf/W and energy cost are shown as unavailable; nothing is estimated.

- **Wall meter:** on a run's result page, Power → enter load (and optionally idle) watts. Basis: *measured*.
- **BMC Redfish (whole system, read-only):** create `BENCHLAB_SECRETS_DIR/redfish.json` (mode 0600, owned by the
  service account):

  ```json
  {"rack1-server": {"url": "https://bmc-rack1.example.net", "username": "readonly",
                    "password_file": "/etc/rizobench/secrets/rack1.pw", "ca_file": "/etc/rizobench/bmc-ca.pem",
                    "path": "/redfish/v1/Chassis/System.Embedded.1/Power"}}
  ```

  Then set the host's *Redfish endpoint key* (Hosts → host → Edit) to `rack1-server`. The server samples
  `PowerConsumedWatts` during that host's runs with HTTP GET only, verifying TLS (`ca_file` or the system store). A
  guest linked to that physical parent inherits the key, and its readings are labelled as whole-chassis power shared
  with other workloads. In Compose, put the password and CA files under `/data/secrets/`, because the root filesystem
  is read-only.
- **RAPL (Linux, CPU package and DRAM only):** the agent installer enables `rizobench-power.service` when the machine
  exposes RAPL counters. These readings are shown as *measured-partial* and never used for perf/W or TCO.

## Agent-side configuration

Each agent's behaviour is governed by its **local safety policy** on the host, not by the server. See
[AGENTS.md](AGENTS.md#the-local-safety-policy).
