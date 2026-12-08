#!/usr/bin/env bash
# Remove the Rizo BenchLab agent from this machine.
#
#   uninstall.sh [--keep-config]
#
# Stops and removes the services, the release files, the local state (credential, spool, scratch) and the rizobench
# account. Benchmark history on the central server is unaffected: revoke or remove the host there (Hosts > host >
# Revoke / Remove) so the old credential can never be used again.
set -euo pipefail
KEEP=0
[ "${1:-}" = "--keep-config" ] && KEEP=1
[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }

for u in rizobench-agent.service rizobench-power.service rizobench-inventory.timer rizobench-inventory.service; do
  systemctl disable --now "$u" 2>/dev/null || true
  rm -f "/etc/systemd/system/$u"
done
rm -rf /etc/systemd/system/rizobench-agent.service.d
systemctl daemon-reload

# Scratch directories named in the local policy (only disposable rizobench-job-* directories and fio files live there).
if [ -r /etc/rizobench-agent/policy.conf ]; then
  sed -n '/^\[scratch\]/,/^\[/p' /etc/rizobench-agent/policy.conf | grep -E '^[a-z0-9_-]+ *= */' | sed 's/^[^=]*= *//' |
  while read -r d; do
    [ -d "$d" ] && find "$d" -maxdepth 1 -name 'rizobench-job-*' -user rizobench -exec rm -rf -- {} + 2>/dev/null || true
    rmdir "$d" 2>/dev/null || true
  done
fi
rm -rf /opt/rizobench-agent /var/lib/rizobench-agent /var/lib/rizobench-agent-root
if [ "$KEEP" -eq 0 ]; then rm -rf /etc/rizobench-agent; fi
id rizobench >/dev/null 2>&1 && userdel rizobench 2>/dev/null || true
getent group rizobench >/dev/null && groupdel rizobench 2>/dev/null || true
echo "rizobench agent removed$([ $KEEP -eq 1 ] && echo ' (kept /etc/rizobench-agent)'). Packages installed as dependencies (sysbench, fio, stress-ng, dmidecode, numactl) were left in place."
echo "Now revoke or remove this host in BenchLab > Hosts."
