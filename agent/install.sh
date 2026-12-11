#!/usr/bin/env bash
# Rizo BenchLab agent installer. Served by the central server at /agent/install.sh with the bundle checksum filled in.
#
#   install.sh --server URL [--ca FILE] --token-file FILE [--class vm|physical|container|standalone]   # install + enrol
#   install.sh --server URL --upgrade [--force]                                                          # upgrade in place
#   add --gpu to either form to let the agent reach the GPU for the native GPU tests; --no-gpu takes that away again
#
# Idempotent: re-running keeps the existing identity, policy and history. It never starts a benchmark.
# TLS is always verified (the private CA given with --ca, or the system trust store). There is no option to disable it.
set -euo pipefail
umask 022

BUNDLE_SHA256="@@BUNDLE_SHA256@@"
BUNDLE_FILE="@@BUNDLE_FILE@@"
AGENT_VERSION="@@AGENT_VERSION@@"
SERVER="@@SERVER_URL@@"

PREFIX=/opt/rizobench-agent
ETC=/etc/rizobench-agent
STATE=/var/lib/rizobench-agent
PRIV=/var/lib/rizobench-agent-root
UNITDIR=/etc/systemd/system
USER_NAME=rizobench
CA_IN="" TOKEN_FILE="" CLASS="" UPGRADE=0 FORCE=0 GPU=""

die() { echo "install.sh: ERROR: $*" >&2; exit 1; }
say() { echo "install.sh: $*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --server) SERVER="${2%/}"; shift 2 ;;
    --ca) CA_IN="$2"; shift 2 ;;
    --token-file) TOKEN_FILE="$2"; shift 2 ;;
    --class) CLASS="$2"; shift 2 ;;
    --upgrade) UPGRADE=1; shift ;;
    --force) FORCE=1; shift ;;
    --gpu) GPU=yes; shift ;;
    --no-gpu) GPU=no; shift ;;
    *) die "unknown option $1" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
case "$SERVER" in https://*) ;; *) die "--server must be an https:// URL" ;; esac
case "$BUNDLE_SHA256" in *@@*) die "this installer must be downloaded from the BenchLab server" ;; esac

# ---------------------------------------------------------------- platform checks
[ -r /etc/os-release ] || die "cannot identify the operating system (/etc/os-release missing)"
. /etc/os-release
OS_LIKE=" ${ID:-} ${ID_LIKE:-} "
case "$OS_LIKE" in
  *" debian "*|*" ubuntu "*) PKG=apt ;;
  *) die "unsupported distribution '${PRETTY_NAME:-$ID}': this installer supports Debian and Ubuntu (apt). See the admin README for manual installation." ;;
esac
[ -d /run/systemd/system ] || die "systemd is not running (PID 1); the agent needs systemd"
ARCH=$(uname -m)
case "$ARCH" in x86_64|aarch64) ;; *) die "unsupported architecture $ARCH" ;; esac
VIRT=$(systemd-detect-virt 2>/dev/null || true)
if [ -z "$CLASS" ]; then
  case "$VIRT" in
    none|"") CLASS=physical ;;
    lxc|lxc-libvirt|systemd-nspawn|docker|podman|openvz|container-other|wsl) CLASS=container ;;
    *) CLASS=vm ;;
  esac
fi
case "$CLASS" in physical|vm|container|standalone) ;; *) die "--class must be physical, vm, container or standalone" ;; esac
say "OS ${PRETTY_NAME:-$ID}, arch $ARCH, virtualisation '${VIRT:-unknown}', policy class '$CLASS'"

# ---------------------------------------------------------------- CA (verified TLS from the first request)
mkdir -p "$ETC"
CURL_CA=()
if [ -n "$CA_IN" ]; then
  [ -s "$CA_IN" ] || die "CA file $CA_IN is empty or missing"
  grep -q "BEGIN CERTIFICATE" "$CA_IN" || die "CA file is not a PEM certificate"
  install -m 0644 -o root -g root "$CA_IN" "$ETC/ca.pem.new" && mv -f "$ETC/ca.pem.new" "$ETC/ca.pem"
fi
[ -s "$ETC/ca.pem" ] && CURL_CA=(--cacert "$ETC/ca.pem")
fetch() { curl -fsS --proto =https --tlsv1.2 --retry 3 --max-time 120 "${CURL_CA[@]}" -o "$2" "$SERVER$1"; }

# ---------------------------------------------------------------- upgrade guard
if [ "$UPGRADE" -eq 1 ]; then
  [ -e "$PREFIX/current" ] || die "no existing installation to upgrade"
  if [ "$FORCE" -ne 1 ] && [ -r "$STATE/state.json" ] && grep -Eq '"current_job"[[:space:]]*:[[:space:]]*\{' "$STATE/state.json"; then
    die "a benchmark job is running; wait for it to finish (or re-run with --force to interrupt it)"
  fi
fi

# ---------------------------------------------------------------- dependencies (signed distribution repositories only)
need_pkgs=()
for p in python3 sysbench fio stress-ng openssl dmidecode curl ca-certificates; do
  dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || need_pkgs+=("$p")
done
opt_pkgs=()
dpkg-query -W -f='${Status}' numactl 2>/dev/null | grep -q "install ok installed" || opt_pkgs+=(numactl)
if [ ${#need_pkgs[@]} -gt 0 ] || [ ${#opt_pkgs[@]} -gt 0 ]; then
  say "installing packages: ${need_pkgs[*]} ${opt_pkgs[*]}"
  export DEBIAN_FRONTEND=noninteractive
  apt-get -o DPkg::Lock::Timeout=300 update -qq
  # apt verifies every package against the distribution's signed Release files.
  [ ${#need_pkgs[@]} -eq 0 ] || apt-get -o DPkg::Lock::Timeout=300 install -y -qq --no-install-recommends "${need_pkgs[@]}" >/dev/null \
    || die "could not install ${need_pkgs[*]} (Ubuntu: enable the 'universe' component for sysbench/stress-ng)"
  [ ${#opt_pkgs[@]} -eq 0 ] || apt-get -o DPkg::Lock::Timeout=300 install -y -qq --no-install-recommends "${opt_pkgs[@]}" >/dev/null \
    || say "numactl not available; NUMA tests will be skipped"
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || die "python3 >= 3.9 is required"

# ---------------------------------------------------------------- bundle: download, verify checksum, unpack
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
say "downloading agent $AGENT_VERSION"
fetch "/agent/bundle/$BUNDLE_FILE" "$TMP/$BUNDLE_FILE"
echo "$BUNDLE_SHA256  $TMP/$BUNDLE_FILE" | sha256sum -c --quiet - || die "bundle checksum mismatch: refusing to install"
REL="$PREFIX/releases/$AGENT_VERSION-${BUNDLE_SHA256:0:12}"
if [ ! -x "$REL/rizobench-agent" ]; then
  mkdir -p "$REL.tmp" && tar -xzf "$TMP/$BUNDLE_FILE" -C "$REL.tmp" --no-same-owner --no-same-permissions
  if [ "$ARCH" = aarch64 ]; then           # select the AArch64 memory helpers when the bundle carries them
    if [ -x "$REL.tmp/bin/aarch64/memlat" ] && [ -x "$REL.tmp/bin/aarch64/membw" ]; then
      mv -f "$REL.tmp/bin/aarch64/memlat" "$REL.tmp/bin/aarch64/membw" "$REL.tmp/bin/"
    else
      rm -f "$REL.tmp/bin/memlat" "$REL.tmp/bin/membw"
      say "this bundle has no AArch64 memory helpers; memory latency/bandwidth tests will be unavailable"
    fi
  fi
  rm -rf "$REL.tmp/bin/aarch64"
  # the native CPU and GPU helpers are built for x86-64 only; without them their tests are not offered on this host
  [ "$ARCH" = x86_64 ] || rm -f "$REL.tmp/bin/cpubench" "$REL.tmp/bin/gpubench"
  chown -R root:root "$REL.tmp"; chmod -R go-w "$REL.tmp"; chmod 755 "$REL.tmp/rizobench-agent" "$REL.tmp"/*.sh
  [ ! -d "$REL.tmp/bin" ] || chmod 755 "$REL.tmp"/bin/* 2>/dev/null || true
  rm -rf "$REL"; mv "$REL.tmp" "$REL"
fi
chmod 755 "$PREFIX" "$PREFIX/releases"

# ---------------------------------------------------------------- account and directories
if ! id "$USER_NAME" >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$STATE" --no-create-home --shell /usr/sbin/nologin "$USER_NAME"
  say "created system account $USER_NAME"
fi
install -d -m 0750 -o root -g "$USER_NAME" "$ETC"
[ ! -e "$ETC/ca.pem" ] || chmod 0644 "$ETC/ca.pem"
install -d -m 0750 -o "$USER_NAME" -g "$USER_NAME" "$STATE"
install -d -m 0755 -o root -g root "$PRIV"
if [ ! -e "$ETC/policy.conf" ]; then
  python3 -I -c "import sys; sys.path.insert(0, '$REL'); from rizobench_agent.policy import render_default; print(render_default('$CLASS', gpu='$GPU' == 'yes'), end='')" > "$ETC/policy.conf.new"
  install -m 0640 -o root -g "$USER_NAME" "$ETC/policy.conf.new" "$ETC/policy.conf" && rm -f "$ETC/policy.conf.new"
  say "wrote default local safety policy $ETC/policy.conf (class $CLASS)"
else
  say "keeping existing local policy $ETC/policy.conf"
  # An unedited generation-1 default (agents <= 2.3) becomes the generation-2 default; an edited file is never touched.
  MIGRATED=$(RIZOBENCH_ETC=$ETC "$REL/rizobench-agent" policy-migrate) || die "policy migration failed"
  say "$MIGRATED"
fi

# Validate policy with the new release and grant write access to exactly the scratch directories it names.
SCRATCH=$(RIZOBENCH_ETC=$ETC "$REL/rizobench-agent" policy-check) || die "local policy is invalid; fix $ETC/policy.conf and re-run"
mkdir -p "$UNITDIR/rizobench-agent.service.d"
{
  echo "# Generated by install.sh from $ETC/policy.conf [scratch]; re-run the installer after changing it."
  echo "[Service]"
  while IFS= read -r d; do
    [ -n "$d" ] || continue
    install -d -m 0750 -o "$USER_NAME" -g "$USER_NAME" "$d"
    echo "ReadWritePaths=$d"
  done <<<"$SCRATCH"
} > "$UNITDIR/rizobench-agent.service.d/10-scratch.conf"

# GPU access is opt-in. The unit hides every device (PrivateDevices=yes). --gpu writes a drop-in that shows the agent the
# DRM and NVIDIA character devices only and adds the groups that own them. No driver, package or kernel setting is
# touched. Without either flag an existing choice is kept.
GPUCONF="$UNITDIR/rizobench-agent.service.d/20-gpu.conf"
if [ "$GPU" = yes ]; then
  {
    echo "# Generated by install.sh --gpu. Remove with install.sh --upgrade --no-gpu."
    echo "[Service]"
    echo "PrivateDevices=no"
    echo "DevicePolicy=closed"
    awk '/^Character devices:/{c=1;next} /^Block devices:/{c=0} c && ($2=="drm" || $2 ~ /^nvidia/){print "DeviceAllow=char-" $2 " rw"}' /proc/devices
    for g in render video; do getent group "$g" >/dev/null && echo "SupplementaryGroups=$g"; done
  } > "$GPUCONF"
  say "GPU access enabled for the agent ($GPUCONF)"
  grep -Eq '^[[:space:]]*allowed_categories[[:space:]]*=.*\bgpu\b' "$ETC/policy.conf" \
    || say "GPU tests also need 'gpu' in allowed_categories in $ETC/policy.conf (an existing policy is never edited)"
elif [ "$GPU" = no ]; then
  rm -f "$GPUCONF"; say "GPU access removed from the agent"
fi

# ---------------------------------------------------------------- activate release + units
ln -sfn "$REL" "$PREFIX/current.new" && mv -Tf "$PREFIX/current.new" "$PREFIX/current"
for u in rizobench-agent.service rizobench-inventory.service rizobench-inventory.timer rizobench-power.service; do
  install -m 0644 "$REL/systemd/$u" "$UNITDIR/$u"
done
systemctl daemon-reload
systemctl start rizobench-inventory.service || say "privileged inventory failed (continuing; memory module details unavailable)"
systemctl enable --quiet rizobench-inventory.timer && systemctl start rizobench-inventory.timer
if [ -r /sys/class/powercap/intel-rapl/intel-rapl:0/energy_uj ] && [ "$CLASS" != container ]; then
  systemctl enable --quiet --now rizobench-power.service && say "RAPL energy sampler enabled"
fi
# Keep the two newest releases for rollback.
ls -1dt "$PREFIX"/releases/*/ 2>/dev/null | tail -n +3 | while read -r old; do
  [ "$(readlink -f "$old")" = "$(readlink -f "$PREFIX/current")" ] || rm -rf -- "$old"
done

agent() { runuser -u "$USER_NAME" -- env RIZOBENCH_ETC=$ETC RIZOBENCH_STATE=$STATE RIZOBENCH_PRIV=$PRIV "$PREFIX/current/rizobench-agent" "$@"; }

# ---------------------------------------------------------------- enrolment
if [ "$UPGRADE" -eq 1 ]; then
  systemctl restart rizobench-agent.service
  say "upgraded to $AGENT_VERSION; waiting for heartbeat"
elif [ -s "$STATE/credential.json" ] && systemctl is-active --quiet rizobench-agent.service && agent status >/dev/null 2>&1; then
  say "already enrolled and connected; the supplied token was NOT used (revoke it in BenchLab > Hosts)"
  systemctl restart rizobench-agent.service
else
  [ -n "$TOKEN_FILE" ] && [ -s "$TOKEN_FILE" ] || die "an enrolment token is required (--token-file)"
  install -m 0600 -o "$USER_NAME" -g "$USER_NAME" "$TOKEN_FILE" "$STATE/.enroll-token"
  ENROLL_ARGS=(enroll --server "$SERVER" --token-file "$STATE/.enroll-token")
  [ ! -s "$ETC/ca.pem" ] || ENROLL_ARGS+=(--ca "$ETC/ca.pem")
  [ ! -s "$STATE/credential.json" ] || ENROLL_ARGS+=(--force)
  systemctl stop rizobench-agent.service 2>/dev/null || true
  if ! agent "${ENROLL_ARGS[@]}"; then rm -f "$STATE/.enroll-token"; die "enrolment failed"; fi
  rm -f "$STATE/.enroll-token"
  systemctl enable --quiet rizobench-agent.service
  systemctl restart rizobench-agent.service
fi
systemctl enable --quiet rizobench-agent.service

if agent status --wait-heartbeat 60 >"$TMP/status.json"; then
  say "agent $AGENT_VERSION is running and connected to $SERVER"
else
  cat "$TMP/status.json" >&2 || true
  journalctl -u rizobench-agent.service -n 20 --no-pager >&2 || true
  die "agent installed but no heartbeat within 60 s (see above)"
fi
say "done. No benchmark has been run; start one from the BenchLab Run page. Local policy: $ETC/policy.conf"
