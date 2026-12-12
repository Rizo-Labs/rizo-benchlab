# Quick start

This takes you from nothing to a first benchmark result in about 15 minutes. You need:

- **A server host:** Linux amd64 with Docker Engine 24 or newer and the Compose v2 plugin, 2 CPUs, 2 GB RAM and
  10 GB of disk.
- **One machine to benchmark:** Debian 12/13 or Ubuntu 22.04/24.04 with systemd, x86_64. It needs administrator
  access, outbound HTTPS to the server and its distribution's package repositories (the agent installs `sysbench`,
  `fio`, `stress-ng` and `numactl`). Storage tests need about 10 GB free on its scratch filesystem: twice the test file
  plus the local policy's reserve (`min_free_scratch_gb`, 8 GB by default; see [AGENTS.md](AGENTS.md#the-local-safety-policy)).
- **A name for the server** that resolves on the agent machine and in your browser. A DNS record or an `/etc/hosts`
  entry is fine. Use the same hostname in the browser and on every agent. A bare IP address can fail
  with Caddy's internal TLS because some clients omit the server name (SNI) when connecting by IP.

The `docker` commands below assume your account may use Docker (a member of the `docker` group); otherwise prefix
them with `sudo`.

Other installation routes (native Linux server, your own certificates, public ACME certificates) are in
[INSTALLATION.md](INSTALLATION.md).

## 1. Start the server

```bash
git clone https://github.com/rizo-labs/rizo-benchlab.git
cd rizo-benchlab/deploy/docker
cp env.example .env
```

Or, from the release download: `tar -xzf rizo-benchlab-compose-2.7.0-beta.tar.gz && cd rizo-benchlab-compose-2.7.0-beta`
(check it first with `sha256sum --ignore-missing -c SHA256SUMS`). The kit holds the same files plus this documentation.

Edit `.env` and set `BENCHLAB_HOSTNAME` (for example `benchlab.example.internal`). Leave `BENCHLAB_TLS=internal`: Caddy
then runs a private certificate authority for this server alone, and BenchLab embeds its root certificate in every agent
install command, so agents verify the server from their very first request.

```bash
docker compose up -d
docker compose ps                # benchlab becomes "healthy" within about 30 seconds
```

The application container runs as an unprivileged user with a read-only filesystem. Only Caddy publishes ports (443
and 80).

## 2. Create the administrator

```bash
docker compose exec benchlab benchlab create-admin --stdout
```

This prints a generated one-time password. Without `--stdout`, the password is written to `ADMIN-HANDOVER.txt` in the
data volume instead. Before signing in, export the public CA certificate on the Docker host. If the file is
not ready, wait for the `ca-export` service to copy it and retry.

```bash
docker compose exec -T benchlab cat /trust/ca.pem > benchlab-ca.pem
curl --fail --cacert benchlab-ca.pem https://benchlab.example.internal/healthz  # use your hostname
```

Import that certificate into the browser's trust store using a trusted transfer from the Docker host.
Open `https://<BENCHLAB_HOSTNAME>/` and check that the browser accepts the certificate without a warning.
Sign in as `admin`, then change the password under **Settings → Account** (or with `POST /api/auth/password`; see
[API.md](API.md#accounts)).

## 3. Add a host

1. Open **Hosts → Add host**. Choose **Linux**, enter a name, and pick the classification that describes the machine.
   *VM* suits a virtual machine. *Physical* marks a production machine: saturating and storage jobs then need explicit
   confirmation on each run.
2. Copy the command. It is shown once, works once and expires after the validity you choose (one hour by default in the web interface).
3. Paste it into a shell on the target machine as a user who can `sudo`.

The installer verifies TLS against the embedded CA, installs the benchmark tools from your distribution's signed
repositories and checks the agent bundle's SHA-256. It then creates the unprivileged `rizobench` account, writes the
local safety policy `/etc/rizobench-agent/policy.conf`, enrols, and waits for the first heartbeat:

```
install.sh: agent 2.7.0 is running and connected to https://benchlab.example.internal
install.sh: done. No benchmark has been run; start one from the BenchLab Run page.
```

The host now shows as **Idle** on the Hosts page, with its CPU, memory and storage inventory.

Without a browser, the server prints the same one-time command, which you then run on the target:

```bash
docker compose exec -T benchlab benchlab enroll-command --name web01 --class vm > enrol.sh   # valid for 30 minutes
ssh web01 'sudo bash -s' < enrol.sh && rm enrol.sh
```

## 4. Run a benchmark

Open **Run**, choose the **quick** profile, select the host and review the estimate. By default, the Run page uses one
worker fewer than the smallest selected host has CPUs. If you raise the thread count to every logical CPU, the review
step asks you to confirm full-host saturation. Start the run: results appear live and are complete in under a minute on
most machines.

From the server shell (the CLI uses the profile's settings as they are, all logical CPUs included, so it needs the same
confirmation):

```bash
docker compose exec benchlab benchlab run --host <name> --profile quick --confirm-saturation --wait
```

A host whose local policy says `production = yes` (the default for `--class physical`) also needs
`--confirm-production` before storage tests are queued, as the web interface asks.

`--wait` prints one JSON summary per run. The exit status is 0 when every run is `done`, 1 when the host or profile is
unknown or the host name is ambiguous (the message lists the matching ids; give an id instead), 3 when the run was
refused (the reason is printed) and 4 when a run finished `partial` or `failed` (each test's error is in the summary).

## 5. Next steps

- Read the local policy on the host and adjust it if necessary: [AGENTS.md](AGENTS.md#the-local-safety-policy).
- Run the **standard** or **thorough** profiles, and **dram-qualification** for memory-configuration work:
  [METHODOLOGY.md](METHODOLOGY.md).
- Compare runs (**Compare**), watch for regressions (**Overview**), and add purchase candidates (**Procurement**). Set
  your currency and electricity price under Procurement → Assumptions.
- Set up backups: [INSTALLATION.md](INSTALLATION.md#backup-and-restore).

If something does not work, see [Troubleshooting](AGENTS.md#troubleshooting).
