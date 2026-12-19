#!/usr/bin/env bash
# Managed by Perimeter (Ansible role "host_updates"). Do not edit by hand.
# Writes pending-update / reboot metrics for Prometheus' textfile collector (Debian/Ubuntu).
# Same metric contract as host-updates-dnf.sh, except:
#   - classes are only security|other (apt has no bugfix/enhancement typing; those are 0),
#   - host_updates_security_pending counts security PACKAGES under severity="unknown",
#   - host_updates_cves_pending is not emitted (no CVE data without a USN database),
#   - reboot: /var/run/reboot-required (Ubuntu), else newest /boot/vmlinuz-* != running kernel.
# Usage: host-updates-apt.sh <textfile-dir>
set -uo pipefail
export LC_ALL=C

dir="${1:?textfile dir required}"
out="$dir/host_updates.prom"
history_glob="${APT_HISTORY_GLOB:-/var/log/apt/history.log*}"
reboot_file="${REBOOT_FILE:-/var/run/reboot-required}"
tmp="$(mktemp "$dir/.host_updates.prom.XXXXXX")" || exit 1
trap 'rm -f "$tmp" "$tmp.sec"' EXIT
now="$(date +%s)"
ok=1

last_success="$(awk '$1=="host_updates_last_success_timestamp_seconds"{print $2}' "$out" 2>/dev/null)"

# First-seen tracking for pending security packages (host-local state, so the "how long has a
# security update been waiting" question doesn't depend on Prometheus retention or on unrelated
# package upgrades). Only updated on a successful check.
state_dir="${STATE_DIR:-/var/lib/host-updates}"
state="$state_dir/security-first-seen"
oldest_seen=""
update_first_seen() {   # $1 = file with one pending security package per line
  mkdir -p "$state_dir" || return 1
  local new; new="$(mktemp "$state_dir/.first-seen.XXXXXX")" || return 1
  touch "$state"
  sort -u "$1" | awk -v now="$now" -v st="$state" '
    BEGIN { while ((getline l < st) > 0) { split(l, a, " "); seen[a[1]] = a[2] } }
    $1 != "" { print $1, (($1 in seen) ? seen[$1] : now) }' > "$new" || { rm -f "$new"; return 1; }
  mv -f "$new" "$state"
  oldest_seen="$(awk 'NR == 1 || $2 < m { m = $2 } END { if (NR) print m }' "$state")"
}

# Fresh package lists. Waits for apt-daily / unattended-upgrades instead of failing on the lock.
apt-get update -qq -o DPkg::Lock::Timeout=600 -o Acquire::Retries=3 >/dev/null 2>&1 || ok=0

# Simulated full upgrade: "Inst <pkg> [old] (<new> <origin>, <origin> [arch])".
# Held packages (e.g. alloy) are not listed, which is what we want.
sim="$(apt-get -s -o Debug::NoLocking=1 dist-upgrade 2>/dev/null)" || ok=0

reboot=0; [[ -e "$reboot_file" ]] && reboot=1
# Debian/PVE/PBS never write $reboot_file: compare the newest installed kernel with the running
# one (full version string; PVE kernels end in -pve). No /boot/vmlinuz-* (e.g. Jetson's
# /boot/Image) means no kernel check.
if [[ $reboot -eq 0 ]]; then
  newest="$(ls ${BOOT_GLOB:-/boot/vmlinuz-*} 2>/dev/null | sed 's|.*/vmlinuz-||' | sort -V | tail -1)"
  [[ -n "$newest" && "$newest" != "$(uname -r)" ]] && reboot=1
fi

# Last history entry that upgraded packages (apt, unattended-upgrades, Ansible: all log here).
last_applied="$(zcat -f $history_glob 2>/dev/null | awk '
  /^Start-Date:/ { s = $2 " " $3 }
  /^Upgrade:/    { if (s > best) best = s }
  END { if (best != "") print best }')"
last_applied_ts=""
[[ -n "$last_applied" ]] && last_applied_ts="$(date -d "$last_applied" +%s 2>/dev/null)"

{
  echo "# HELP host_updates_check_success 1 if the last update check fully succeeded."
  echo "# TYPE host_updates_check_success gauge"
  echo "host_updates_check_success $ok"
  echo "# HELP host_updates_check_timestamp_seconds Time of the last update check attempt."
  echo "# TYPE host_updates_check_timestamp_seconds gauge"
  echo "host_updates_check_timestamp_seconds $now"
  [[ $ok -eq 1 ]] && last_success="$now"
  if [[ -n "$last_success" ]]; then
    echo "# HELP host_updates_last_success_timestamp_seconds Time of the last fully successful update check."
    echo "# TYPE host_updates_last_success_timestamp_seconds gauge"
    echo "host_updates_last_success_timestamp_seconds $last_success"
  fi

  if [[ $ok -eq 1 ]]; then
    printf '%s\n' "$sim" | awk -v secfile="$tmp.sec" '
      $1 == "Inst" { if ($0 ~ /-security[ ,\]]/) sec[$2] = 1; else if (!($2 in sec)) oth[$2] = 1 }
      END {
        printf "" > secfile
        for (p in sec) { s++; delete oth[p]; print p > secfile }
        for (p in oth) o++
        print "# HELP host_updates_pending Pending package updates, each counted under its most urgent advisory type."
        print "# TYPE host_updates_pending gauge"
        printf "host_updates_pending{class=\"security\"} %d\n", s
        printf "host_updates_pending{class=\"bugfix\"} 0\n"
        printf "host_updates_pending{class=\"enhancement\"} 0\n"
        printf "host_updates_pending{class=\"other\"} %d\n", o
        print "# HELP host_updates_security_pending Pending security updates by severity (apt: packages, severity unknown)."
        print "# TYPE host_updates_security_pending gauge"
        n = split("critical important moderate low", sv, " ")
        for (i = 1; i <= n; i++) printf "host_updates_security_pending{severity=\"%s\"} 0\n", sv[i]
        printf "host_updates_security_pending{severity=\"unknown\"} %d\n", s
      }'
    update_first_seen "$tmp.sec" || true
    if [[ -n "$oldest_seen" ]]; then
      echo "# HELP host_updates_security_oldest_seen_timestamp_seconds When this host first saw its oldest still-pending security update."
      echo "# TYPE host_updates_security_oldest_seen_timestamp_seconds gauge"
      echo "host_updates_security_oldest_seen_timestamp_seconds $oldest_seen"
    fi
  fi
  echo "# HELP host_reboot_required 1 if updated core libraries or the kernel need a reboot."
  echo "# TYPE host_reboot_required gauge"
  echo "host_reboot_required $reboot"
  if [[ -n "$last_applied_ts" ]]; then
    echo "# HELP host_updates_last_applied_timestamp_seconds Time of the last package transaction that upgraded packages."
    echo "# TYPE host_updates_last_applied_timestamp_seconds gauge"
    echo "host_updates_last_applied_timestamp_seconds $last_applied_ts"
  fi
} > "$tmp"

chmod 0644 "$tmp" && mv -f "$tmp" "$out"
rm -f "$tmp.sec"
trap - EXIT
[[ $ok -eq 1 ]]
