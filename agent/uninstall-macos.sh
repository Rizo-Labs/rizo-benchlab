#!/bin/bash
# Remove only paths and launchd records created by the BenchLab macOS installer.
set -euo pipefail
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
KEEP_CONFIG=0
case "${1:-}" in "") ;; --keep-config) KEEP_CONFIG=1 ;; *) echo "usage: uninstall-macos.sh [--keep-config]" >&2; exit 2 ;; esac
[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
LABEL=com.rizobenchlab.agent
PLIST=/Library/LaunchDaemons/$LABEL.plist
launchctl bootout system "$PLIST" >/dev/null 2>&1 || true
rm -f "$PLIST"
# Records left by earlier releases under another label are identified by the program they run.
for p in /Library/LaunchDaemons/*.plist; do
  if [ -f "$p" ] && grep -q '<string>/Library/RizoBenchLab/current/macos/run-agent.sh</string>' "$p"; then
    launchctl bootout system "$p" >/dev/null 2>&1 || true
    rm -f -- "$p"
  fi
done
if [ "$KEEP_CONFIG" -eq 0 ]; then
  rm -rf /Library/RizoBenchLab
elif [ -d /Library/RizoBenchLab ]; then
  find /Library/RizoBenchLab -mindepth 1 -maxdepth 1 ! -name etc -exec rm -rf {} +
fi
rm -rf /var/db/rizobench-agent /var/db/rizobench-agent-priv
rm -f /var/log/rizobench-agent.log
# macOS can refuse to delete an account (eDSPermissionError) even for root. The group is then kept with it, so that a
# later install finds both, and the refusal is reported instead of claiming a complete removal.
ACCOUNT_KEPT=0
if id _rizobench >/dev/null 2>&1 && [ "$(id -u _rizobench)" = 480 ] && [ "$(id -g _rizobench)" = 480 ]; then
  if dscl . -delete /Users/_rizobench >/dev/null 2>&1; then
    dscl . -delete /Groups/_rizobench >/dev/null 2>&1 || true
  else
    ACCOUNT_KEPT=1
  fi
fi
if [ "$ACCOUNT_KEPT" -eq 1 ]; then
  cat >&2 <<'MSG'
uninstall-macos.sh: macOS refused to delete the hidden service account _rizobench (uid 480). It has no password, home
directory or login shell, owns nothing now, and a later BenchLab install reuses it. macOS checks the deletion against
the Full Disk Access of the app that runs the command, so grant it to that app (Terminal: System Settings > Privacy &
Security > Full Disk Access; SSH: "Allow full disk access for remote users" under General > Sharing > Remote Login),
then run:
  sudo dscl . -delete /Users/_rizobench && sudo dscl . -delete /Groups/_rizobench
MSG
  echo "BenchLab macOS agent removed except for the _rizobench account (see above). Revoke or remove the host in BenchLab > Hosts."
else
  echo "BenchLab macOS agent removed. Revoke or remove the host in BenchLab > Hosts."
fi
