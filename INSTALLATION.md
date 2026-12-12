# Installation and operations

- [Choosing an installation](#choosing-an-installation)
- [Docker Compose](#docker-compose)
- [Native Linux server](#native-linux-server)
- [TLS and agent trust](#tls-and-agent-trust)
- [Agent bundles](#agent-bundles)
- [Backup and restore](#backup-and-restore)
- [Upgrade and rollback](#upgrade-and-rollback)
- [Uninstall](#uninstall)

## Choosing an installation

| | Docker Compose | Native Linux |
|---|---|---|
| Host | Any Linux amd64 with Docker Engine 24+ and Compose v2 | Debian 12/13 or Ubuntu 24.04 (amd64), systemd, Python 3.11+ (not Ubuntu 22.04) |
| TLS | Included (Caddy): private CA, your certificate, or ACME | Bring your own reverse proxy (samples for Caddy and nginx) |
| Agent bundles | Built into the image (Linux x86-64 + AArch64 helpers, Windows x64) | From the release download, or built on the host |
| Upgrades | Pull the new image, `docker compose up -d` | Re-run the installer from the new release |

Both run the same application: FastAPI on Uvicorn with a SQLite database in WAL mode. Size the host for the web
interface, not the benchmarks; agents do the measuring. One CPU and 1 GB of RAM serve dozens of agents. The database
grows by roughly 50–200 KB per run.

## Docker Compose

```bash
git clone https://github.com/rizo-labs/rizo-benchlab.git     # or: tar -xzf rizo-benchlab-compose-2.7.0-beta.tar.gz
cd rizo-benchlab/deploy/docker                           #     cd rizo-benchlab-compose-2.7.0-beta
cp env.example .env
$EDITOR .env                                             # BENCHLAB_HOSTNAME at minimum
docker compose up -d
docker compose exec benchlab benchlab create-admin --stdout
```

For internal TLS, set `BENCHLAB_HOSTNAME` to a name that resolves on every client via DNS or a hosts file.
Use that name in the URL. Clients connecting by IP may omit SNI and receive a TLS alert even when the IP
is in the certificate. See [the CA verification steps](QUICKSTART.md#2-create-the-administrator).

The stack has three services:

| Service | Role | Privileges |
|---|---|---|
| `benchlab` | Application on port 8472, not published: reachable on the internal compose network (and, like any bridge network, from the Docker host itself) | uid 10001, read-only root filesystem, all capabilities dropped, `no-new-privileges` |
| `caddy` | TLS on 443 (and 80 for redirects/ACME) | Root inside the container (the upstream image's default), every capability dropped except `NET_BIND_SERVICE`, `no-new-privileges` |
| `ca-export` | Copies the *public* root certificate of Caddy's internal CA to the `trust` volume (never the key) | No network; root inside the container with only `CHOWN`, `FOWNER`, `DAC_OVERRIDE` (to read Caddy's 0600 CA files), `no-new-privileges`; the CA volume is mounted read-only |

Volumes: `benchlab-data` holds the database, backups, master key and agent bundles. `caddy-data` holds certificates and
the internal CA, including its private key, so protect it as you would a key. `trust` holds the exported CA certificate.

Verify a download first with `sha256sum --ignore-missing -c SHA256SUMS` (and see [SECURITY.md](SECURITY.md#verifying-releases)).
The `docker` commands in this document assume your account may use Docker; otherwise prefix them with `sudo`.

To build the image yourself instead of pulling it (from a git checkout or the source tarball's `deploy/docker`; the
Compose kit has no build context):

```bash
docker compose build          # uses ../../Dockerfile; builds the agent bundles from source
```

**Hosts without registry access.** On a machine that can pull, save both images, then load them on the server:

```bash
docker pull ghcr.io/rizo-labs/rizo-benchlab:2.7.0-beta
docker pull caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
docker tag caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0 caddy:2.11.9-alpine
docker save -o benchlab-images.tar ghcr.io/rizo-labs/rizo-benchlab:2.7.0-beta caddy:2.11.9-alpine
# on the server:
docker load -i benchlab-images.tar
echo BENCHLAB_CADDY_IMAGE=caddy:2.11.9-alpine >> .env
docker compose up -d --pull never
```

`docker load` keeps tags but not registry digests, so the digest-pinned Caddy reference in `compose.yaml` cannot be
found after loading; `BENCHLAB_CADDY_IMAGE` points Compose at the loaded tag instead. Compare `docker image ls --no-trunc`
image IDs on both machines if you want to confirm the copy.

**Networking.** The application allows clients only from `BENCHLAB_ALLOW` (default: loopback, RFC 1918 and IPv6 ULA
ranges) and believes `X-Forwarded-For` only from the Caddy container's fixed address. If agents or browsers reach the
server from public addresses, add those networks to `BENCHLAB_ALLOW`. If `172.31.250.0/24` collides with a network you
route, change `BENCHLAB_SUBNET` and the two addresses together. See [CONFIGURATION.md](CONFIGURATION.md).

**Ports other than 443.** Set `BENCHLAB_HTTPS_PORT=8443` and `BENCHLAB_PUBLIC_URL=https://<name>:8443`. The public URL is
what agents are told to use, so it must be exactly the URL that reaches Caddy.

## Native Linux server

From an extracted release source tree (`rizo-benchlab-2.7.0-beta.tar.gz`) on the server:

```bash
sudo deploy/linux/install-server.sh \
  --public-url https://benchlab.example.internal \
  --ca-file /path/to/ca.pem \
  --bundles /path/to/rizo-benchlab-agent-bundles-2.7.0-beta
sudo benchlab-admin create-admin
```

The installer:

- installs `python3-venv`, `sqlite3` and `curl` from your distribution;
- creates the `benchlab` system account;
- installs the release side by side under `/opt/rizo-benchlab/releases/`, with a virtual environment built from the
  hash-locked `requirements.lock` (binary wheels only);
- writes `/etc/rizobench/benchlab.env` (only if absent);
- installs `benchlab.service` (hardened systemd unit) and a daily backup timer;
- starts the service on `127.0.0.1:8472` and waits for it to become healthy.

Instead of `--bundles`, `--build-bundles` compiles the Linux agent bundle on the host. That also needs `gcc` and the
static C library, which the installer adds. With `aarch64-linux-gnu-gcc` and `libc6-dev-arm64-cross` installed, the
bundle also gets AArch64 helpers. The Windows bundle needs `gcc-mingw-w64-x86-64-posix`. Use `scripts/build-agent-bundle.sh`
directly for that.

**Reverse proxy.** The service speaks plain HTTP on loopback. Put a TLS proxy in front of it (see
`deploy/linux/Caddyfile.example` and `deploy/linux/nginx.conf.example`). If the proxy is on another host, set
`BENCHLAB_HOST` to an address that proxy can reach, and set `BENCHLAB_TRUSTED_PROXIES` to the proxy's address.

For example, with a private CA from `deploy/make-local-ca.sh` and the distribution's Caddy package:

```bash
sudo deploy/make-local-ca.sh /root/benchlab-ca benchlab.example.internal 192.0.2.10   # before install-server.sh
sudo apt install caddy
sudo install -d -m 0750 -o root -g caddy /etc/caddy/certs
sudo install -m 0644 -o root -g caddy /root/benchlab-ca/server.pem /etc/caddy/certs/benchlab.pem
sudo install -m 0640 -o root -g caddy /root/benchlab-ca/server-key.pem /etc/caddy/certs/benchlab-key.pem
sed 's/benchlab.example.internal/YOUR-NAME/' deploy/linux/Caddyfile.example | sudo tee /etc/caddy/Caddyfile
sudo systemctl restart caddy
```

Pass `--ca-file /root/benchlab-ca/ca.pem` to `install-server.sh`.

Administration uses the wrapper, which runs the CLI with the service's identity and environment:

```bash
sudo benchlab-admin enroll-command --name web01 --class vm | ssh web01 'sudo bash -s'
sudo benchlab-admin backup
sudo benchlab-admin reset-password --username admin
journalctl -u benchlab -f
```

## TLS and agent trust

Agents always verify the server's certificate. There is no option to disable verification. The install command that
the server generates carries the CA certificate to trust, so a new host needs no prior configuration:

| Your situation | Server setting | Agent trust |
|---|---|---|
| No PKI (lab, home, small office) | Compose `BENCHLAB_TLS=internal`, or `deploy/make-local-ca.sh` for a native install | The private CA is embedded in install commands and pinned |
| An internal CA you already run | Certificate from your CA on the proxy; `BENCHLAB_AGENT_CA_FILE=<your CA certificate>` | Your CA is embedded and pinned |
| Public certificate (ACME) | Compose `BENCHLAB_TLS=you@example.com` | Linux/Windows: enrol with "target already trusts the CA" (system trust store). macOS: set `BENCHLAB_AGENT_CA_FILE` to the issuing root (for example ISRG Root X1). The macOS bootstrap always pins an explicit root. |

`deploy/make-local-ca.sh OUTDIR NAME [IP...]` creates a CA and a server certificate with `openssl` on the local machine.
Keep `ca-key.pem` offline, because it is only needed to issue a new server certificate. Do not install a lab CA into
the trust stores of machines you do not control. Agents pin it explicitly and do not need it in the system store.

Changing the CA later means existing agents no longer trust the server. Re-run the install command (Hosts → host →
Re-enrol) on each host, or keep the old CA signing the new certificate.

## Agent bundles

The server publishes agent bundles under `/agent/`. Every install and upgrade command verifies the bundle's SHA-256
against the server's manifest, fetched over the pinned TLS connection.

The container image builds its own bundles, and the release's bundles download is built separately. Both carry the same
version and commit, but their checksums differ (different build environments and archive timestamps). This is
expected: each server's agents are verified against that server's own manifest.

| Bundle | Source in the container image | Native install |
|---|---|---|
| Linux (`rizobench-agent-<v>-<commit>.tar.gz`): Python agent + static memory helpers for x86-64 and AArch64 | Built into the image | `--bundles` or `--build-bundles` |
| Windows x64 (`rizobench-agent-win64-<v>-<commit>.zip`): embedded CPython + helpers + service host | Built into the image | `--bundles`, or `scripts/build-agent-bundle.sh OUT win64` |
| macOS arm64 (`macos/rizobench-agent-macos-arm64-<v>-<commit>.tar.gz`) | Included when the image was built with `MACOS_BUNDLE_DIR` (release images are) | `--bundles` (release download), or build on a Mac with `scripts/build-agent-macos-bundle.sh` |

To add or replace a bundle by hand, copy the bundle file and its manifest into the bundle directory
(`/data/agent-bundle/` in the container, `/var/lib/benchlab/agent-bundle/` natively; macOS under `macos/`). Copy the bundle
first and the manifest last. The container seeds its own bundles at start and never overwrites a bundle file or a
manifest it did not ship.

## Backup and restore

Everything that matters is in the data directory:

| Item | Why it matters |
|---|---|
| `benchlab.db` | All hosts, runs, results, users, candidates and audit history |
| `secrets/master.key` | Derives every agent credential. **Without it, every agent must be re-enrolled.** |
| `agent-bundle/` | Can be rebuilt; convenient to keep |
| Caddy's internal CA (Compose, `BENCHLAB_TLS=internal` only) | Agents pin this CA. **A new CA means every agent must be reinstalled.** Not needed with your own certificate or ACME |

**Online backup** (consistent while the server runs):

```bash
docker compose exec benchlab benchlab backup                 # -> /data/backups/benchlab-YYYYMMDD-HHMMSS.db, newest 30 kept
sudo benchlab-admin backup                                   # native; the benchlab-backup.timer also runs daily
```

Copy the backup, `master.key` and (Compose with the internal CA) the CA off the host, and keep them as secrets:

```bash
# Compose (copy into a directory that does not exist yet: a second copy into an existing one nests inside it)
docker compose cp benchlab:/data/backups ./benchlab-backups
docker compose cp benchlab:/data/secrets/master.key ./benchlab-backups/master.key
docker compose cp caddy:/data/caddy/pki ./benchlab-backups/caddy-pki                  # internal CA only; includes its key
sudo chown -R "$USER" ./benchlab-backups      # only if you ran the copies with sudo
chmod -R go= ./benchlab-backups

# Native
sudo install -d -m 0700 ./benchlab-backups
sudo cp /var/lib/benchlab/backups/benchlab-YYYYMMDD-HHMMSS.db /var/lib/benchlab/secrets/master.key ./benchlab-backups/
```

Then move the directory to another machine, for example `scp -r ./benchlab-backups backup-host:benchlab-$(date +%F)`
(use `sudo` to read the native copy), and delete the local copy. Compose has no backup timer: schedule
`docker compose exec -T benchlab benchlab backup` (cron or a systemd timer) if you want one, as the native install does.

**Restore** (Compose): stop the application, copy the backup in as the database, remove the WAL files, start.

```bash
docker compose stop benchlab
# Files are streamed in: the container's user (uid 10001, no capabilities) cannot read the 0600 backup files directly.
docker compose run --rm --no-deps -T --entrypoint sh benchlab -c \
  'umask 077 && mkdir -p /data/secrets && cat > /data/benchlab.db && rm -f /data/benchlab.db-wal /data/benchlab.db-shm' \
  < benchlab-backups/benchlab-YYYYMMDD-HHMMSS.db
docker compose run --rm --no-deps -T --entrypoint sh benchlab -c 'umask 077 && cat > /data/secrets/master.key' \
  < benchlab-backups/master.key
# internal CA only, when the caddy-data volume was lost:
tar -C benchlab-backups -cf - caddy-pki | docker compose run --rm --no-deps -T --entrypoint sh caddy -c \
  'mkdir -p /data/caddy && rm -rf /data/caddy/pki /data/caddy/caddy-pki && tar -xof - -C /data/caddy && mv /data/caddy/caddy-pki /data/caddy/pki'
docker compose up -d
```

This works on a new host too: copy the Compose directory (with `.env` and `certs/`) and the backups, then run the
commands above before the first `docker compose up`.

**Restore** (native). On a new host, run `install-server.sh` with the same `--public-url` and CA first, and put the
same TLS certificate on the proxy, then:

```bash
sudo systemctl stop benchlab
sudo install -m 0600 -o benchlab -g benchlab /path/to/benchlab-YYYYMMDD-HHMMSS.db /var/lib/benchlab/benchlab.db
sudo rm -f /var/lib/benchlab/benchlab.db-wal /var/lib/benchlab/benchlab.db-shm
sudo install -m 0600 -o benchlab -g benchlab /path/to/master.key /var/lib/benchlab/secrets/master.key
sudo systemctl start benchlab
```

After a restore, runs that were in flight when the backup was taken are marked *interrupted* once their lease grace
period passes. Agents reconnect on their own, as long as `master.key` is the one they enrolled with.

## Upgrade and rollback

Agents keep working across server upgrades and are **never upgraded remotely**. After a server upgrade, Settings →
Agents lists outdated agents with the upgrade command for each platform (see [AGENTS.md](AGENTS.md#upgrade)).

**Compose:**

```bash
docker compose exec benchlab benchlab backup
# set BENCHLAB_IMAGE in .env to the new tag (or git pull and docker compose build)
docker compose up -d
```

At start, the container takes a pre-migration backup automatically if the schema changes, migrates, and publishes the
new agent bundles. To roll back, set the previous image tag. If the newer release changed the schema, also restore the
backup taken before the upgrade.

**Native upgrade.** Extract the new source and agent archives side by side after checking their hashes.
Run the installer with the new bundles so Settings can offer the new agents. Omitting `--bundles` keeps
the previous downloads. The existing server configuration is preserved.

```bash
cd rizo-benchlab-2.7.0-beta
sudo deploy/linux/install-server.sh --bundles "$PWD/../rizo-benchlab-agent-bundles-2.7.0-beta"
```

The installer backs up the database to `backups/pre-upgrade-<version>-<timestamp>.db`, switches `/opt/rizo-benchlab/current` to the
new release and restarts. To roll back:

```bash
sudo deploy/linux/rollback-server.sh                                    # same schema
sudo deploy/linux/rollback-server.sh --restore /var/lib/benchlab/backups/pre-upgrade-<version>-<stamp>.db
```

A rollback keeps the agent bundles the newer release published, so agents already upgraded stay on the newer agent
(the agent protocol is unchanged within 2.x; a newer agent working with the rolled-back server was qualified for
2.5.x). Downgrading agents is not a supported operation in this release.

Runs in progress survive a short server restart: agents keep measuring, and after a restart the server waits
`BENCHLAB_AGENT_GRACE_S` (default 120 s) for them to reconnect before treating a lease as lost. A run whose lease does
expire is marked *interrupted* and is never retried automatically. Upgrading while the queue is idle avoids that.

## Uninstall

Uninstall agents first (each host's uninstall command is under Hosts → host, and in [AGENTS.md](AGENTS.md#uninstall)),
or revoke them in the UI, which makes each agent stop itself.

**Compose:**

```bash
docker compose down              # keeps the volumes (data, certificates)
docker compose down --volumes    # also deletes all data, the master key and the internal CA
```

**Native:**

```bash
sudo deploy/linux/uninstall-server.sh            # keeps /var/lib/benchlab and /etc/rizobench
sudo deploy/linux/uninstall-server.sh --purge    # removes data, configuration and the benchlab account
```

Neither removes what you set up around BenchLab: the reverse proxy and its configuration and certificates (for example
`/etc/caddy/Caddyfile` and `/etc/caddy/certs/`), or distribution packages the installers added (`python3-venv` and
`sqlite3` on the server; `sysbench`, `fio`, `stress-ng`, `numactl` and `dmidecode` on agents). Remove those with your
package manager if nothing else uses them.
