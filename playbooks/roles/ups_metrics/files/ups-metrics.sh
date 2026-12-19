#!/usr/bin/env bash
# Managed by Perimeter (Ansible role "ups_metrics"). Do not edit by hand.
# Read-only: runs `upsc` only. Writes ups.prom atomically for Prometheus' textfile collector.
# If upsc fails the file is still written with ups_up 0 (and no readings), so staleness and
# "UPS unreachable" are both alertable.
# Usage: ups-metrics.sh <ups>@<host> <textfile-dir>
set -uo pipefail
export LC_ALL=C

ups="${1:?ups@host required}"
dir="${2:?textfile dir required}"
name="${ups%@*}"
out="$dir/ups.prom"
tmp="$(mktemp "$dir/.ups.prom.XXXXXX")" || exit 1
trap 'rm -f "$tmp"' EXIT

data="$(upsc "$ups" 2>/dev/null)" && [[ -n "$data" ]] && up=1 || up=0
val() { awk -v k="$1" 'index($0, k ": ") == 1 { print substr($0, length(k) + 3); exit }' <<<"$data"; }
esc() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }

gauge() {  # metric, upsc key, help: emitted only when upsc reports a number for it
  local v; v="$(val "$2")"
  [[ "$v" =~ ^-?[0-9]+(\.[0-9]+)?$ ]] || return 0
  echo "# HELP $1 $3"; echo "# TYPE $1 gauge"; echo "$1 $v"
}

{
  echo "# HELP ups_up 1 if upsc returned data for the UPS."
  echo "# TYPE ups_up gauge"
  echo "ups_up $up"
  if [[ $up -eq 1 ]]; then
    status=" $(val ups.status) "
    echo "# HELP ups_status 1 if the flag is set in ups.status (OL online, OB on battery, LB low battery, ...)."
    echo "# TYPE ups_status gauge"
    for f in OL OB LB CHRG DISCHRG RB BYPASS OVER TRIM BOOST; do
      [[ "$status" == *" $f "* ]] && v=1 || v=0
      echo "ups_status{flag=\"$f\"} $v"
    done
    gauge ups_battery_charge_percent  battery.charge  "Battery charge (%)."
    gauge ups_battery_runtime_seconds battery.runtime "Estimated runtime on battery (s)."
    gauge ups_load_percent            ups.load        "UPS load (% of capacity)."
    gauge ups_input_voltage_volts     input.voltage   "Input (mains) voltage (V)."
    gauge ups_battery_voltage_volts   battery.voltage "Battery voltage (V)."
    model="$(val device.model)"; [[ -n "$model" ]] || model="$(val ups.model)"
    mfr="$(val device.mfr)";     [[ -n "$mfr" ]]   || mfr="$(val ups.mfr)"
    echo "# HELP ups_info UPS identity."
    echo "# TYPE ups_info gauge"
    echo "ups_info{ups=\"$(esc "$name")\",model=\"$(esc "$model")\",mfr=\"$(esc "$mfr")\"} 1"
  fi
  echo "# HELP ups_last_poll_timestamp_seconds Time of the last poll attempt."
  echo "# TYPE ups_last_poll_timestamp_seconds gauge"
  echo "ups_last_poll_timestamp_seconds $(date +%s)"
} > "$tmp"

chmod 0644 "$tmp" && mv -f "$tmp" "$out"
trap - EXIT
