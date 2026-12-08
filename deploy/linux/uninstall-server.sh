#!/usr/bin/env bash
# Remove a native Rizo BenchLab server installation.
#   sudo deploy/linux/uninstall-server.sh            # remove software and units; KEEP data, backups and configuration
#   sudo deploy/linux/uninstall-server.sh --purge    # also delete /var/lib/benchlab, /etc/rizobench and the account
# Enrolled agents are not touched; uninstall them on each host (Hosts > host > Uninstall shows the command).
set -euo pipefail
PURGE=0
case "${1:-}" in "") ;; --purge) PURGE=1 ;; *) echo "usage: uninstall-server.sh [--purge]" >&2; exit 2 ;; esac
[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
systemctl disable --now benchlab.service benchlab-backup.timer 2>/dev/null || true
rm -f /etc/systemd/system/benchlab.service /etc/systemd/system/benchlab-backup.service /etc/systemd/system/benchlab-backup.timer
rm -f /var/lib/systemd/timers/stamp-benchlab-backup.timer      # Persistent=true bookkeeping
systemctl daemon-reload
rm -rf /opt/rizo-benchlab /usr/local/sbin/benchlab-admin
if [ "$PURGE" -eq 1 ]; then
  rm -rf /var/lib/benchlab /etc/rizobench
  id benchlab >/dev/null 2>&1 && userdel benchlab 2>/dev/null || true
  echo "BenchLab server removed, including its data and configuration."
else
  echo "BenchLab server software removed. Data kept in /var/lib/benchlab (database, backups, master key, bundles) and"
  echo "configuration in /etc/rizobench; re-run install-server.sh to reinstall on the same data."
fi
