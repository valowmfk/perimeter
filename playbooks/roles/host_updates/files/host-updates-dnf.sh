#!/usr/bin/env bash
# Managed by Perimeter (Ansible role "host_updates"). Do not edit by hand.
# Writes pending-update / advisory / reboot metrics for Prometheus' textfile collector.
# Usage: host-updates-dnf.sh <textfile-dir>
set -uo pipefail
export LC_ALL=C

dir="${1:?textfile dir required}"
out="$dir/host_updates.prom"
tmp="$(mktemp "$dir/.host_updates.prom.XXXXXX")" || exit 1
trap 'rm -f "$tmp" "$tmp.sec"' EXIT
now="$(date +%s)"
ok=1

# Keep the last successful check time across failures (read from the previous file).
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

# Fresh metadata (cheap when unchanged: only repomd.xml is re-fetched).
dnf -q makecache --refresh >/dev/null 2>&1 || ok=0

# Pending packages, as name.arch (dnf check-update: 0 = none, 100 = some, else error).
pending="$(dnf -q check-update 2>/dev/null)"; rc=$?
if [[ $rc -ne 0 && $rc -ne 100 ]]; then ok=0; fi
pending="$(printf '%s\n' "$pending" | awk '/^Obsoleting/{exit} NF==3 && $1 ~ /\./ {print $1}' | sort -u)"

# Advisories for pending packages: "<id> <type-or-severity/Sec.> <nevra>".
adv="$(dnf -q updateinfo list --available 2>/dev/null)" || ok=0
cves="$(dnf -q updateinfo list --available --security --with-cve 2>/dev/null \
  | awk '$1 ~ /^CVE-/ {print $1}' | sort -u | wc -l)" || ok=0

# Reboot owed? needs-restarting -r: 0 = no, 1 = yes, else error.
needs-restarting -r >/dev/null 2>&1; rc=$?
case $rc in 0) reboot=0 ;; 1) reboot=1 ;; *) reboot=""; ok=0 ;; esac

# Last transaction that upgraded packages ("U" in the actions column).
last_applied="$(dnf -q history list 2>/dev/null | awk -F'|' 'NR>2 && $4 ~ /U/ {gsub(/^ +| +$/,"",$3); print $3; exit}')"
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
    # Each pending package is counted once, under its most urgent advisory type.
    printf '%s\n' "$adv" | awk -v pend="$pending" -v secfile="$tmp.sec" '
      function nameof(nevra,   n) {            # name-ver-rel.arch -> name.arch
        n = nevra; arch = n; sub(/.*\./, "", arch); sub(/\.[^.]+$/, "", n)
        sub(/-[^-]+-[^-]+$/, "", n); return n "." arch }
      BEGIN { split(pend, p, "\n"); for (i in p) if (p[i] != "") pkg[p[i]] = "other"
              rank["security"]=3; rank["bugfix"]=2; rank["enhancement"]=1; rank["other"]=0
              split("critical important moderate low unknown", sv, " ") }
      NF >= 3 {
        t = $2
        if (t ~ /\/Sec\.$/) { cls = "security"; s = tolower(t); sub(/\/sec\.$/, "", s)
                              if (s !~ /^(critical|important|moderate|low)$/) s = "unknown"
                              if (!($1 in seen)) { seen[$1]=1; sev[s]++ } }
        else if (t == "bugfix" || t == "enhancement") cls = t
        else next
        n = nameof($3)
        if ((n in pkg) && rank[cls] > rank[pkg[n]]) pkg[n] = cls
      }
      END {
        printf "" > secfile
        for (n in pkg) { cnt[pkg[n]]++; if (pkg[n] == "security") print n > secfile }
        print "# HELP host_updates_pending Pending package updates, each counted under its most urgent advisory type."
        print "# TYPE host_updates_pending gauge"
        split("security bugfix enhancement other", cl, " ")
        for (i = 1; i <= 4; i++) printf "host_updates_pending{class=\"%s\"} %d\n", cl[i], cnt[cl[i]]
        print "# HELP host_updates_security_pending Pending security advisories by vendor severity."
        print "# TYPE host_updates_security_pending gauge"
        for (i = 1; i <= 5; i++) printf "host_updates_security_pending{severity=\"%s\"} %d\n", sv[i], sev[sv[i]]
      }'
    update_first_seen "$tmp.sec" || true
    if [[ -n "$oldest_seen" ]]; then
      echo "# HELP host_updates_security_oldest_seen_timestamp_seconds When this host first saw its oldest still-pending security update."
      echo "# TYPE host_updates_security_oldest_seen_timestamp_seconds gauge"
      echo "host_updates_security_oldest_seen_timestamp_seconds $oldest_seen"
    fi
    echo "# HELP host_updates_cves_pending Distinct CVEs fixed by pending security updates."
    echo "# TYPE host_updates_cves_pending gauge"
    echo "host_updates_cves_pending $cves"
  fi
  if [[ -n "$reboot" ]]; then
    echo "# HELP host_reboot_required 1 if updated core libraries or the kernel need a reboot."
    echo "# TYPE host_reboot_required gauge"
    echo "host_reboot_required $reboot"
  fi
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
