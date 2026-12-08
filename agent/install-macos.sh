#!/bin/bash
# Native Apple Silicon installer. Served by BenchLab with bundle pin placeholders filled.
set -euo pipefail
umask 077
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

BUNDLE_SHA256="@@BUNDLE_SHA256@@"
BUNDLE_FILE="@@BUNDLE_FILE@@"
AGENT_VERSION="@@AGENT_VERSION@@"
SERVER_URL="@@SERVER_URL@@"
ROOT=/Library/RizoBenchLab
ETC=$ROOT/etc
STATE=/var/db/rizobench-agent
PRIV=/var/db/rizobench-agent-priv
LABEL=com.rizobenchlab.agent
PLIST=/Library/LaunchDaemons/$LABEL.plist
LOG=/var/log/rizobench-agent.log
TOKEN_FILE= CA_FILE= CA_B64= CLASS=physical UPGRADE=0 FORCE=0

die() { echo "install-macos.sh: ERROR: $*" >&2; exit 1; }
say() { echo "install-macos.sh: $*"; }

while [ "$#" -gt 0 ]; do
  case "$1" in
    --server) SERVER_URL=${2%/}; shift 2 ;;
    --ca-file) CA_FILE=$2; shift 2 ;;
    --ca-b64) CA_B64=$2; shift 2 ;;
    --token-file) TOKEN_FILE=$2; shift 2 ;;
    --class) CLASS=$2; shift 2 ;;
    --upgrade) UPGRADE=1; shift ;;
    --force) FORCE=1; shift ;;
    *) die "unknown option $1" ;;
  esac
done
[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
[ "$(uname -s)/$(uname -m)" = Darwin/arm64 ] || die "requires native Apple Silicon macOS (no Rosetta)"
case "$SERVER_URL" in https://*) ;; *) die "--server must be an https:// URL" ;; esac
case "$BUNDLE_SHA256" in *@@*) die "download this installer from BenchLab" ;; esac
case "$CLASS" in physical|vm|container|standalone) ;; *) die "invalid --class" ;; esac
[ -z "$CA_FILE" ] || [ -z "$CA_B64" ] || die "use only one of --ca-file and --ca-b64"
if [ -L "$ROOT/current" ] && [ "$UPGRADE" -eq 0 ]; then
  UPGRADE=1
  say "existing installation detected; preserving its credential during guarded update"
fi

# Earlier releases registered the same program under another launchd label. Such a record is identified by the program
# it runs (never by name), stopped like the current one, and replaced once the new record is loaded.
LEGACY_PLIST=
for p in /Library/LaunchDaemons/*.plist; do
  if [ "$p" != "$PLIST" ] && [ -f "$p" ] && grep -q '<string>/Library/RizoBenchLab/current/macos/run-agent.sh</string>' "$p"; then
    LEGACY_PLIST=$p; break
  fi
done
stop_agent_service() {
  local p found=0
  for p in "$PLIST" ${LEGACY_PLIST:+"$LEGACY_PLIST"}; do
    [ -f "$p" ] || continue
    found=1
    launchctl bootout system "$p" >/dev/null 2>&1 || die "could not stop the existing launchd agent safely"
  done
  [ "$found" -eq 1 ] || die "could not stop the existing launchd agent safely (no launchd record)"
}

TMP=$(mktemp -d /private/tmp/rizobench-macos.XXXXXX)
STAGE=
LOCK_DIR=/var/db/rizobench-agent-install.lock
LOCK_CREATED=0
TOKEN_STAGED=
CA_STAGED=
SERVICE_STOPPED=0
INSTALL_DONE=0
OLD_CURRENT=
OLD_CA=0
OLD_INSTALLATION=0
CA_COMMITTED=0
CURRENT_COMMITTED=0
cleanup() {
  [ -z "$STAGE" ] || rm -rf -- "$STAGE"
  [ -z "$TOKEN_STAGED" ] || rm -f -- "$TOKEN_STAGED"
  [ -z "$CA_STAGED" ] || rm -f -- "$CA_STAGED"
  if [ "$INSTALL_DONE" -eq 0 ]; then
    if [ "$SERVICE_STOPPED" -eq 1 ]; then launchctl bootout system "$PLIST" >/dev/null 2>&1 || true; fi
    if [ "$CURRENT_COMMITTED" -eq 1 ]; then
      if [ -n "$OLD_CURRENT" ]; then
        (umask 022; ln -s "$OLD_CURRENT" "$ROOT/current.restore.$$") 2>/dev/null && "$REL/python/bin/python3.12" -I -c 'import os,sys; os.replace(sys.argv[1], sys.argv[2])' "$ROOT/current.restore.$$" "$ROOT/current" >/dev/null 2>&1 || true
      else
        rm -f "$ROOT/current"
      fi
    fi
    if [ "$CA_COMMITTED" -eq 1 ]; then
      if [ "$OLD_CA" -eq 1 ] && [ -f "$TMP/previous-ca.pem" ]; then
        install -o root -g wheel -m 0644 "$TMP/previous-ca.pem" "$ETC/ca.pem" 2>/dev/null || true
      else
        rm -f "$ETC/ca.pem"
      fi
    fi
    if [ -f "$TMP/previous-installation.txt" ]; then
      install -o root -g wheel -m 0644 "$TMP/previous-installation.txt" "$ROOT/INSTALLATION.txt" 2>/dev/null || true
    elif [ "$OLD_INSTALLATION" -eq 0 ]; then
      rm -f "$ROOT/INSTALLATION.txt"
    fi
    # Once enrolled, keep the replacement credential. The server has superseded the old one.
    if [ "$SERVICE_STOPPED" -eq 1 ] && [ -n "$OLD_CURRENT" ] && [ -f "$PLIST" ]; then
      launchctl bootstrap system "$PLIST" >/dev/null 2>&1 || true
      launchctl enable "system/$LABEL" >/dev/null 2>&1 || true
      launchctl kickstart -k "system/$LABEL" >/dev/null 2>&1 || true
    elif [ "$SERVICE_STOPPED" -eq 1 ] && [ -n "$OLD_CURRENT" ] && [ -n "$LEGACY_PLIST" ] && [ -f "$LEGACY_PLIST" ]; then
      launchctl bootstrap system "$LEGACY_PLIST" >/dev/null 2>&1 || true
    fi
  fi
  [ "$LOCK_CREATED" -eq 0 ] || rmdir "$LOCK_DIR" 2>/dev/null || true
  rm -rf "$TMP"
}
trap cleanup EXIT
mkdir "$LOCK_DIR" 2>/dev/null || die "another BenchLab macOS installer is running (or stale lock exists at $LOCK_DIR)"
LOCK_CREATED=1
chmod 0700 "$LOCK_DIR"

# Establish a strict private-CA trust root before the first network request.
mkdir -p "$ETC"
if [ -n "$CA_FILE" ]; then
  [ -s "$CA_FILE" ] || die "CA file is empty or missing"
  cp "$CA_FILE" "$TMP/ca-candidate.pem"
elif [ -n "$CA_B64" ]; then
  printf '%s' "$CA_B64" | /usr/bin/base64 -D > "$TMP/ca-candidate.pem" || die "invalid base64 CA"
elif [ "$UPGRADE" -eq 1 ] && [ -s "$ETC/ca.pem" ]; then
  cp "$ETC/ca.pem" "$TMP/ca-candidate.pem"
else
  die "a private CA is required (--ca-file or --ca-b64)"
fi
grep -q 'BEGIN CERTIFICATE' "$TMP/ca-candidate.pem" || die "CA input is not a PEM certificate"
/usr/bin/openssl x509 -in "$TMP/ca-candidate.pem" -noout >/dev/null 2>&1 || die "CA input is not a valid PEM certificate"

if [ "$UPGRADE" -eq 1 ]; then
  [ -L "$ROOT/current" ] || die "no existing installation to upgrade"
  OLD_CURRENT=$(readlink "$ROOT/current")
  [ ! -s "$ETC/ca.pem" ] || { cp "$ETC/ca.pem" "$TMP/previous-ca.pem"; OLD_CA=1; }
  [ ! -s "$ROOT/INSTALLATION.txt" ] || { cp "$ROOT/INSTALLATION.txt" "$TMP/previous-installation.txt"; OLD_INSTALLATION=1; }
  if [ "$FORCE" -ne 1 ] && [ -r "$STATE/state.json" ] && grep -q '"current_job"[[:space:]]*:[[:space:]]*{' "$STATE/state.json"; then
    die "a benchmark is active; wait for it to finish before upgrading"
  fi
  # Stop polling before inspecting state, so a lease cannot appear after the guard.
  stop_agent_service
  SERVICE_STOPPED=1
  if [ "$FORCE" -ne 1 ] && [ -r "$STATE/state.json" ] && grep -q '"current_job"[[:space:]]*:[[:space:]]*{' "$STATE/state.json"; then
    die "a benchmark is active; wait for it to finish (the existing agent will be restarted) or use --force to interrupt it"
  fi
elif [ "$FORCE" -eq 1 ] && [ -n "$TOKEN_FILE" ] && [ -L "$ROOT/current" ]; then
  OLD_CURRENT=$(readlink "$ROOT/current")
  [ ! -s "$ETC/ca.pem" ] || { cp "$ETC/ca.pem" "$TMP/previous-ca.pem"; OLD_CA=1; }
  [ ! -s "$ROOT/INSTALLATION.txt" ] || { cp "$ROOT/INSTALLATION.txt" "$TMP/previous-installation.txt"; OLD_INSTALLATION=1; }
  stop_agent_service
  SERVICE_STOPPED=1
fi

fetch() {
  /usr/bin/env -i /usr/bin/ruby --disable-gems - "$TMP/ca-candidate.pem" "$SERVER_URL$1" "$2" <<'RIZOBENCH_FETCH'
@@MACOS_FETCH_RUBY@@
RIZOBENCH_FETCH
}
say "downloading pinned agent $AGENT_VERSION"
fetch "/agent/macos/bundles/$BUNDLE_FILE" "$TMP/$BUNDLE_FILE"
printf '%s  %s\n' "$BUNDLE_SHA256" "$TMP/$BUNDLE_FILE" | /usr/bin/shasum -a 256 -c - >/dev/null || die "bundle checksum mismatch"

install -d -o root -g wheel -m 0755 "$ROOT" "$ROOT/releases" "$ROOT/bin"
REL="$ROOT/releases/$AGENT_VERSION-${BUNDLE_SHA256:0:12}"
if [ -e "$REL" ] && [ ! -x "$REL/python/bin/python3.12" ]; then
  die "release path exists but is incomplete: $REL"
fi
if [ ! -x "$REL/python/bin/python3.12" ]; then
  mkdir "$TMP/unpack"
  /usr/bin/tar -xzf "$TMP/$BUNDLE_FILE" -C "$TMP/unpack"
  [ -x "$TMP/unpack/python/bin/python3.12" ] || die "bundle has no expected native Python runtime"
  [ -x "$TMP/unpack/bin/macbench" ] || die "bundle has no native benchmark helpers"
  [ -x "$TMP/unpack/bin/darwin_guard" ] || die "bundle has no crash cleanup helper"
  STAGE="$ROOT/releases/.stage-$$"
  mkdir "$STAGE"
  ditto "$TMP/unpack" "$STAGE"
  chown -R root:wheel "$STAGE"
  chmod -R go-w "$STAGE"
  chmod 0755 "$STAGE"
  mv "$STAGE" "$REL"
  STAGE=
fi
# Create a locked, non-login system account in the local directory service.
if ! id _rizobench >/dev/null 2>&1; then
  COLLISION=$(dscl . -search /Users UniqueID 480 2>/dev/null | awk '{print $1}' | grep -v '^_rizobench$' || true)
  [ -z "$COLLISION" ] || die "system UID 480 is already assigned to another account"
  GCOLLISION=$(dscl . -search /Groups PrimaryGroupID 480 2>/dev/null | awk '{print $1}' | grep -v '^_rizobench$' || true)
  [ -z "$GCOLLISION" ] || die "system GID 480 is already assigned to another group"
  dscl . -create /Users/_rizobench
  dscl . -create /Users/_rizobench UniqueID 480
  dscl . -create /Users/_rizobench PrimaryGroupID 480
  dscl . -create /Users/_rizobench NFSHomeDirectory /var/empty
  dscl . -create /Users/_rizobench UserShell /usr/bin/false
  dscl . -create /Users/_rizobench RealName 'Rizo BenchLab Agent'
else
  [ "$(id -u _rizobench)" = 480 ] && [ "$(id -g _rizobench)" = 480 ] || die "existing _rizobench account does not match the expected uid/gid"
  [ "$(dscl . -read /Users/_rizobench UserShell | awk '{print $2}')" = /usr/bin/false ] || die "existing _rizobench account has an unexpected login shell"
fi
# The group is checked separately: an uninstall that macOS stopped from deleting the account still removed the group.
if ! dscl . -read /Groups/_rizobench PrimaryGroupID >/dev/null 2>&1; then
  GCOLLISION=$(dscl . -search /Groups PrimaryGroupID 480 2>/dev/null | awk '{print $1}' | grep -v '^_rizobench$' || true)
  [ -z "$GCOLLISION" ] || die "system GID 480 is already assigned to another group"
  dscl . -create /Groups/_rizobench
  dscl . -create /Groups/_rizobench PrimaryGroupID 480
  dscl . -create /Groups/_rizobench RecordName _rizobench
fi

install -d -o root -g wheel -m 0755 "$ETC" "$PRIV" "$ROOT/bin"
install -d -o _rizobench -g _rizobench -m 0700 "$STATE" "$STATE/spool" "$STATE/scratch"
[ ! -L "$LOG" ] || die "the BenchLab log path must be a regular file"
if [ -e "$LOG" ]; then
  [ -f "$LOG" ] || die "the BenchLab log path must be a regular file"
  chown root:_rizobench "$LOG"
  chmod 0660 "$LOG"
else
  install -o root -g _rizobench -m 0660 /dev/null "$LOG"
fi
if [ ! -e "$ETC/policy.conf" ]; then
  "$REL/python/bin/python3.12" -I -c "import sys; sys.path.insert(0, '$REL'); from rizobench_agent.policy import render_default; print(render_default('$CLASS', '$STATE/scratch'), end='')" > "$TMP/policy.conf"
  "$REL/python/bin/python3.12" -I - "$TMP/policy.conf" <<'PY'
from pathlib import Path
import re
import sys
# Tighten the generated default for a workstation, whatever generation's values render_default produced.
p = Path(sys.argv[1]); s = p.read_text()
for key, value in (("max_workers", "2"), ("allow_saturation", "no"), ("max_mem_mb", "768"),
                   ("max_storage_mb", "256"), ("max_job_seconds", "600")):
    s, n = re.subn(r"(?m)^#?\s*" + key + r"\s*=.*$", key + " = " + value, s, count=1)
    if n != 1:
        sys.exit("policy template has no " + key + " line")
p.write_text(s)
PY
  install -o root -g wheel -m 0644 "$TMP/policy.conf" "$ETC/policy.conf"
fi
chown root:wheel "$ETC/policy.conf"
chmod go-w "$ETC/policy.conf"

# Validate the preserved local policy before changing the active release.
RIZOBENCH_ETC="$ETC" "$REL/python/bin/python3.12" -I -c "import sys; sys.path.insert(0, '$REL'); from rizobench_agent.__main__ import main; sys.exit(main())" policy-check >/dev/null || die "local policy is invalid"

if [ ! -s "$STATE/credential.json" ] || { [ "$FORCE" -eq 1 ] && [ -n "$TOKEN_FILE" ]; }; then
  [ -n "$TOKEN_FILE" ] && [ -s "$TOKEN_FILE" ] || die "an enrolment token is required (--token-file)"
  ENROLL_DIR=/var/db/rizobench-agent-enroll
  install -d -o root -g _rizobench -m 0710 "$ENROLL_DIR"
  TOKEN_STAGED=$(mktemp "$ENROLL_DIR/token.XXXXXX")
  cat "$TOKEN_FILE" > "$TOKEN_STAGED"
  chown root:_rizobench "$TOKEN_STAGED"
  chmod 0440 "$TOKEN_STAGED"
  CA_STAGED="$ETC/ca-candidate.$$"
  install -o root -g wheel -m 0644 "$TMP/ca-candidate.pem" "$CA_STAGED"
  ENROLL=("$REL/python/bin/python3.12" -I -c "import sys; sys.path.insert(0, '$REL'); from rizobench_agent.__main__ import main; sys.exit(main())" enroll --server "$SERVER_URL" --token-file "$TOKEN_STAGED" --ca "$CA_STAGED")
  [ "$FORCE" -eq 0 ] || ENROLL+=(--force)
  if ! sudo -n -u _rizobench env RIZOBENCH_ETC="$ETC" RIZOBENCH_STATE="$STATE" RIZOBENCH_PRIV="$PRIV" RIZOBENCH_BIN="$REL/bin" "${ENROLL[@]}" > "$TMP/enroll.out" 2> "$TMP/enroll.err"; then
    cat "$TMP/enroll.err" >&2
    die "enrolment failed; current release and installed CA were preserved"
  fi
  rm -f "$TOKEN_STAGED" "$CA_STAGED"
  TOKEN_STAGED= CA_STAGED=
elif [ "$UPGRADE" -eq 0 ] && [ -n "$TOKEN_FILE" ]; then
  say "existing credential retained; supplied token was not used"
fi

# Commit CA and active-release changes only after checksum, archive, policy and any required enrolment succeeded.
CA_INSTALL_TMP="$ETC/ca.pem.new.$$"
install -o root -g wheel -m 0644 "$TMP/ca-candidate.pem" "$CA_INSTALL_TMP"
mv -f "$CA_INSTALL_TMP" "$ETC/ca.pem"
CA_COMMITTED=1
CURRENT_TMP="$ROOT/current.new.$$"
# Darwin can enforce symlink permissions. The unprivileged daemon needs to
# traverse the root-owned release link even though installer secrets use 077.
(umask 022; ln -s "$REL" "$CURRENT_TMP")
"$REL/python/bin/python3.12" -I -c 'import os,sys; os.replace(sys.argv[1], sys.argv[2])' "$CURRENT_TMP" "$ROOT/current"
CURRENT_COMMITTED=1
PLIST_TMP="$PLIST.new.$$"
install -o root -g wheel -m 0644 "$REL/macos/$LABEL.plist" "$PLIST_TMP"
plutil -lint "$PLIST_TMP" >/dev/null
mv -f "$PLIST_TMP" "$PLIST"
printf 'version=%s\ncommit=%s\nbundle_sha256=%s\npython=%s\n' "$AGENT_VERSION" "$(awk 'NR==2 {print}' "$REL/VERSION")" "$BUNDLE_SHA256" "$("$REL/python/bin/python3.12" -I -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')" > "$TMP/installation.txt"
install -o root -g wheel -m 0644 "$TMP/installation.txt" "$ROOT/INSTALLATION.txt"
launchctl enable "system/$LABEL"
launchctl bootstrap system "$PLIST"
INSTALL_DONE=1
if [ -n "$LEGACY_PLIST" ]; then
  rm -f -- "$LEGACY_PLIST"
  say "replaced the earlier launchd record $(basename "$LEGACY_PLIST") with $LABEL"
fi
STATUS=("$REL/python/bin/python3.12" -I -c "import sys; sys.path.insert(0, '$REL'); from rizobench_agent.__main__ import main; sys.exit(main())" status --wait-heartbeat 60)
if RIZOBENCH_ETC="$ETC" RIZOBENCH_STATE="$STATE" RIZOBENCH_PRIV="$PRIV" RIZOBENCH_BIN="$REL/bin" "${STATUS[@]}" > "$TMP/status.json" 2>/dev/null; then
  say "installed $AGENT_VERSION; launchd service $LABEL is loaded and a heartbeat was recorded; no benchmark was run"
else
  say "installed $AGENT_VERSION; launchd service $LABEL is loaded, connection is pending; no benchmark was run"
fi
