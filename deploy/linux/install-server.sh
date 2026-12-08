#!/usr/bin/env bash
# Native Rizo BenchLab server installation for Debian 12/13 and Ubuntu 22.04/24.04 (systemd).
#
#   sudo deploy/linux/install-server.sh --public-url https://benchlab.example.internal [--ca-file /path/ca.pem]
#                                       [--bundles DIR | --build-bundles] [--listen 127.0.0.1:8472]
#
# Run from an extracted release source tree (or a checkout). Re-running with a newer tree upgrades in place: the
# release is installed side by side, the database is backed up and migrated, and the service restarts on the new
# release; the previous release stays on disk for rollback (see INSTALLATION.md).
#
# The server speaks plain HTTP on the listen address; put a TLS reverse proxy in front of it (sample configurations in
# deploy/linux/). Agents refuse to talk to a server without verified HTTPS.
set -euo pipefail
umask 022

SRC=$(cd "$(dirname "$0")/../.." && pwd)
PREFIX=/opt/rizo-benchlab
ETC=/etc/rizobench
ENVF=$ETC/benchlab.env
DATA=/var/lib/benchlab
SVC_USER=benchlab
PUBLIC_URL="" CA_FILE="" BUNDLES="" BUILD_BUNDLES=0 LISTEN=127.0.0.1:8472 NO_START=0

die() { echo "install-server: ERROR: $*" >&2; exit 1; }
say() { echo "install-server: $*"; }
usage() { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

while [ $# -gt 0 ]; do
  case "$1" in
    --public-url) PUBLIC_URL=${2%/}; shift 2 ;;
    --ca-file) CA_FILE=$2; shift 2 ;;
    --bundles) BUNDLES=$2; shift 2 ;;
    --build-bundles) BUILD_BUNDLES=1; shift ;;
    --listen) LISTEN=$2; shift 2 ;;
    --no-start) NO_START=1; shift ;;
    -h|--help) usage ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
[ -d /run/systemd/system ] || die "systemd is required"
. /etc/os-release
case " ${ID:-} ${ID_LIKE:-} " in *" debian "*|*" ubuntu "*) ;; *) die "supported on Debian and Ubuntu only (found ${PRETTY_NAME:-unknown})" ;; esac
[ -f "$SRC/benchlab/__init__.py" ] && [ -f "$SRC/requirements.lock" ] || die "run from a BenchLab source tree ($SRC is not one)"
VERSION=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$SRC/benchlab/__init__.py")
[ -n "$VERSION" ] || die "cannot read the version from $SRC/benchlab/__init__.py"
HOST=${LISTEN%:*}; PORT=${LISTEN##*:}
case "$PORT" in ''|*[!0-9]*) die "--listen must be ADDRESS:PORT" ;; esac

FIRST=0
if [ ! -f "$ENVF" ]; then
  FIRST=1
  [ -n "$PUBLIC_URL" ] || die "--public-url is required on first installation (the https:// URL agents will use)"
fi
if [ -n "$PUBLIC_URL" ]; then case "$PUBLIC_URL" in https://*) ;; *) die "--public-url must be an https:// URL" ;; esac; fi
if [ -n "$CA_FILE" ]; then
  [ -s "$CA_FILE" ] && grep -q 'BEGIN CERTIFICATE' "$CA_FILE" || die "--ca-file must be a PEM certificate"
  ! grep -q 'PRIVATE KEY' "$CA_FILE" || die "--ca-file contains a private key; give the CA certificate only"
fi

# ---------------------------------------------------------------- packages (signed distribution repositories only)
# Refuse before changing anything when the distribution's Python is too old (Ubuntu 22.04 ships 3.10).
if command -v python3 >/dev/null; then
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' ||
    die "Python 3.11 or newer is required (this system has $(python3 -V 2>&1)); nothing was changed"
fi
need=(python3 python3-venv sqlite3 ca-certificates curl)
[ "$BUILD_BUNDLES" -eq 0 ] || need+=(gcc libc6-dev binutils)
missing=()
for p in "${need[@]}"; do dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || missing+=("$p"); done
if [ ${#missing[@]} -gt 0 ]; then
  say "installing packages: ${missing[*]}"
  DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 update -qq
  DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y -qq --no-install-recommends "${missing[@]}" >/dev/null
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || die "Python 3.11 or newer is required"

# ---------------------------------------------------------------- account and directories
id "$SVC_USER" >/dev/null 2>&1 || useradd --system --user-group --home-dir "$DATA" --no-create-home --shell /usr/sbin/nologin "$SVC_USER"
install -d -m 0750 -o "$SVC_USER" -g "$SVC_USER" "$DATA" "$DATA/backups" "$DATA/agent-bundle"
install -d -m 0700 -o "$SVC_USER" -g "$SVC_USER" "$DATA/secrets"
install -d -m 0755 -o root -g root "$ETC" "$PREFIX" "$PREFIX/releases"

# ---------------------------------------------------------------- release (side by side; previous kept for rollback)
STAMP=$(date +%Y%m%d%H%M%S)
REL="$PREFIX/releases/$VERSION-$STAMP"
say "installing release $VERSION into $REL"
mkdir -p "$REL.tmp"
( cd "$SRC" && tar -cf - benchlab benchcore rizobench_agent agent static scripts/build-agent-bundle.sh requirements.lock \
    $(ls LICENSE* NOTICE* THIRD-PARTY-NOTICES.md 2>/dev/null) ) | tar -xf - -C "$REL.tmp"
install -D -m 0644 "$SRC/deploy/docker/seed_bundles.py" "$REL.tmp/tools/seed_bundles.py"
python3 -m venv "$REL.tmp/.venv"
"$REL.tmp/.venv/bin/pip" install -q --disable-pip-version-check --no-cache-dir --require-hashes --only-binary=:all: \
  -r "$REL.tmp/requirements.lock"
chown -R root:root "$REL.tmp"; chmod -R go-w "$REL.tmp"
mv "$REL.tmp" "$REL"

# ---------------------------------------------------------------- agent bundles
if [ -n "$BUNDLES" ]; then
  [ -f "$BUNDLES/manifest.json" ] || die "--bundles directory has no manifest.json"
  say "publishing prebuilt agent bundles from $BUNDLES"
  BENCHLAB_IMAGE_BUNDLES="$BUNDLES" BENCHLAB_BUNDLE_DIR="$DATA/agent-bundle" python3 -I "$REL/tools/seed_bundles.py"
  chown -R "$SVC_USER:$SVC_USER" "$DATA/agent-bundle"
elif [ "$BUILD_BUNDLES" -eq 1 ]; then
  say "building the Linux agent bundle on this host"
  T=$(mktemp -d); chmod 0755 "$T"
  ( cd "$SRC" && RIZOBENCH_SOURCE_COMMIT=${RIZOBENCH_SOURCE_COMMIT:-release} scripts/build-agent-bundle.sh "$T/out" linux ) >/dev/null
  BENCHLAB_IMAGE_BUNDLES="$T/out" BENCHLAB_BUNDLE_DIR="$DATA/agent-bundle" python3 -I "$REL/tools/seed_bundles.py"
  chown -R "$SVC_USER:$SVC_USER" "$DATA/agent-bundle"
  rm -rf "$T"
elif [ ! -f "$DATA/agent-bundle/manifest.json" ]; then
  say "WARNING: no agent bundle published yet; pass --bundles DIR (release download) or --build-bundles"
fi

# ---------------------------------------------------------------- configuration (never overwritten)
if [ "$FIRST" -eq 1 ]; then
  if [ -n "$CA_FILE" ]; then install -m 0644 -o root -g root "$CA_FILE" "$ETC/agent-ca.pem"; fi
  sed -e "s#@PUBLIC_URL@#$PUBLIC_URL#" -e "s#@HOST@#$HOST#" -e "s#@PORT@#$PORT#" \
      -e "s#@CA@#$([ -n "$CA_FILE" ] && echo "$ETC/agent-ca.pem")#" \
      "$SRC/deploy/linux/benchlab.env.example" > "$ENVF.new"
  install -m 0640 -o root -g "$SVC_USER" "$ENVF.new" "$ENVF"; rm -f "$ENVF.new"
  say "wrote $ENVF (edit it to change networks, proxies or timing; see CONFIGURATION.md)"
elif [ -n "$PUBLIC_URL$CA_FILE" ]; then
  say "NOTE: $ENVF exists and was not changed; edit it to change the public URL or CA"
fi

# ---------------------------------------------------------------- systemd units and admin wrapper
for u in benchlab.service benchlab-backup.service benchlab-backup.timer; do
  install -m 0644 "$SRC/deploy/linux/$u" "/etc/systemd/system/$u"
done
install -m 0755 "$SRC/deploy/linux/benchlab-admin" /usr/local/sbin/benchlab-admin
systemctl daemon-reload

# ---------------------------------------------------------------- switch, migrate (backup first), start
PREV=$(readlink "$PREFIX/current" 2>/dev/null || true)
if [ -f "$DATA/benchlab.db" ]; then
  say "backing up the database before switching releases"
  runuser -u "$SVC_USER" -- env $(grep -v '^#' "$ENVF" | xargs) "$REL/.venv/bin/python" -c \
    "import sys; sys.path.insert(0, '$REL'); from benchlab import db; db.backup_to('$DATA/backups/pre-upgrade-$VERSION-$STAMP.db')"
fi
ln -sfn "$REL" "$PREFIX/current.new" && mv -T "$PREFIX/current.new" "$PREFIX/current"
[ -z "$PREV" ] || echo "$PREV" > "$PREFIX/previous"
systemctl enable --quiet benchlab.service benchlab-backup.timer
if [ "$NO_START" -eq 0 ]; then
  systemctl restart benchlab.service
  systemctl start benchlab-backup.timer
  for _ in $(seq 1 30); do
    curl -fsS --max-time 2 "http://$HOST:$PORT/healthz" >/dev/null 2>&1 && break
    sleep 1
  done
  curl -fsS --max-time 3 "http://$HOST:$PORT/healthz" >/dev/null 2>&1 || {
    journalctl -u benchlab.service -n 30 --no-pager >&2 || true
    die "the service did not become healthy; the previous release is $PREV (see INSTALLATION.md, Rollback)"
  }
fi
say "BenchLab $VERSION is running on http://$HOST:$PORT (put your TLS reverse proxy in front of it)"
if [ "$FIRST" -eq 1 ]; then
  say "next: sudo benchlab-admin create-admin     # one-time administrator credential"
fi
