#!/usr/bin/env bash
# ============================================================
# Move an existing Perimeter install to: root-owned code tree + service-owned state dir.
#
#   sudo bash installer/migrate-state-dir.sh --check   # rehearsal: copies into a temp dir,
#                                                       # compares terraform plans, changes nothing
#   sudo bash installer/migrate-state-dir.sh            # the real migration
#
# Copies (never moves) runtime data into $STATE_DIR, verifies Terraform sees the same
# state from there, then switches the services over. The originals stay in the code
# tree as the rollback until you delete them (rollback steps are printed at the end).
# Env overrides: PERIMETER_ROOT (default /opt/perimeter), PERIMETER_STATE_DIR
# (default /var/lib/perimeter), DOCKER_COMPOSE_DIR (certbot compose files).
# ============================================================
set -euo pipefail

INSTALL_DIR="${PERIMETER_ROOT:-/opt/perimeter}"
STATE_DIR="${PERIMETER_STATE_DIR:-/var/lib/perimeter}"
CHECK=0; [[ "${1:-}" == "--check" ]] && CHECK=1
UNITS=(perimeter perimeter-worker)

ok()   { echo "  ✔ $*"; }
info() { echo "  ℹ $*"; }
die()  { echo "  ✖ $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "run as root (sudo)"
[[ -f "$INSTALL_DIR/perimeter_app.py" ]] || die "no Perimeter install at $INSTALL_DIR"
SVC_USER="$(stat -c %U "$INSTALL_DIR")"
[[ "$SVC_USER" != "root" ]] || die "$INSTALL_DIR is already root-owned — already migrated?"
SVC_GROUP="$(id -gn "$SVC_USER")"
as_svc() { runuser -u "$SVC_USER" -- "$@"; }

if (( CHECK )); then
    STATE_DIR="$(mktemp -d /tmp/perimeter-state-check.XXXXXX)"
    trap 'rm -rf "$STATE_DIR"' EXIT
    info "CHECK mode: rehearsing into $STATE_DIR (deleted afterwards); nothing else changes"
else
    [[ ! -e "$STATE_DIR/vm_track.json" ]] || die "$STATE_DIR already has data — refusing to overwrite"
fi
cd "$INSTALL_DIR"

# ── 1. Copy runtime data ─────────────────────────────────────
mkdir -p "$STATE_DIR"/{state,logs,data,inventories,playbooks,certificates,terraform}
copy() { [[ -e "$1" ]] && cp -a "$1" "$2" && ok "copied $1"; return 0; }
copy vm_track.json "$STATE_DIR/"
[[ -d state ]] && cp -a state/. "$STATE_DIR/state/" && ok "copied state/"
[[ -d logs ]]  && cp -a logs/.  "$STATE_DIR/logs/"  && ok "copied logs/"
[[ -d data ]]  && cp -a data/.  "$STATE_DIR/data/"  && ok "copied data/"
copy inventories/inventory.yml "$STATE_DIR/inventories/"

# Generated / hand-added playbooks: anything in playbooks/ that git doesn't track.
while IFS= read -r f; do
    case "$f" in *.orig|*.orig.old|*.bak|*.swp) continue ;; esac
    mkdir -p "$STATE_DIR/$(dirname "$f")"; cp -a "$f" "$STATE_DIR/$f"; ok "copied $f"
done < <(as_svc git ls-files --others playbooks)

# Certificates: copy the real directory (letsencrypt's live/ -> archive/ links are relative).
OLD_CERTS=""
if [[ -e certificates ]]; then
    OLD_CERTS="$(readlink -f certificates)"
    cp -a "$OLD_CERTS/." "$STATE_DIR/certificates/" && ok "copied certificates ($OLD_CERTS)"
fi

# Terraform: untracked files per workspace (state, tfvars, credentials, .terraform/, lock),
# plus symlinks to the code's *.tf and modules/ — same layout as tf_workspace().
ln -sfn "$INSTALL_DIR/terraform/modules" "$STATE_DIR/terraform/modules"
for ws in linux_vm vthunder_vm vyos_vm; do
    [[ -d "terraform/$ws" ]] || continue
    mkdir -p "$STATE_DIR/terraform/$ws"
    while IFS= read -r f; do
        case "$f" in *.lock|*.bak) continue ;; esac
        mkdir -p "$STATE_DIR/$(dirname "$f")"; cp -a "$f" "$STATE_DIR/$f"
    done < <(as_svc git ls-files --others "terraform/$ws")
    for tf in terraform/"$ws"/*.tf; do ln -sfn "$INSTALL_DIR/$tf" "$STATE_DIR/terraform/$ws/$(basename "$tf")"; done
    ok "terraform/$ws copied and linked"
done
chown -R "$SVC_USER:$SVC_GROUP" "$STATE_DIR"
chmod 0750 "$STATE_DIR"

# ── 2. Verify Terraform sees the same state from the new location ──
# -refresh=false: compares config vs. state only (no Proxmox calls), fast and deterministic.
# Prints "<exit code> <sha256 of the full plan text>"; exit 0 = no changes, 2 = changes, 1 = error.
plan_summary() {
    local out rc=0
    out="$(as_svc terraform -chdir="$1" plan -refresh=false -lock=false -input=false -no-color -detailed-exitcode 2>&1)" || rc=$?
    echo "$rc $(printf '%s' "$out" | sha256sum | cut -c1-16)"
}
for ws in linux_vm vthunder_vm vyos_vm; do
    ls "terraform/$ws"/*.tfstate >/dev/null 2>&1 || continue
    as_svc terraform -chdir="$STATE_DIR/terraform/$ws" init -input=false -no-color >/dev/null 2>&1 \
        || die "terraform init failed in $STATE_DIR/terraform/$ws"
    old="$(plan_summary "$INSTALL_DIR/terraform/$ws")"
    new="$(plan_summary "$STATE_DIR/terraform/$ws")"
    [[ "${old%% *}" != 1 ]] || die "terraform/$ws: plan fails in the OLD location too — fix that first"
    [[ "$old" == "$new" ]] || die "terraform/$ws: plan differs between locations (old: $old, new: $new)"
    ok "terraform/$ws: identical plan from both locations (exit ${new%% *}: $([[ ${new%% *} == 0 ]] && echo no changes || echo existing drift))"
done

if (( CHECK )); then
    echo; ok "Rehearsal passed. Run again without --check to migrate."; exit 0
fi

# ── 3. Switch over ───────────────────────────────────────────
info "Stopping services..."
systemctl stop "${UNITS[@]}"
# Re-sync anything written between the copy and the stop.
for f in vm_track.json inventories/inventory.yml; do [[ -e "$f" ]] && cp -a "$f" "$STATE_DIR/$f"; done
[[ -d state ]] && cp -a state/. "$STATE_DIR/state/"
for ws in linux_vm vthunder_vm vyos_vm; do
    for f in terraform/"$ws"/*.tfstate terraform/"$ws"/*.tfstate.backup terraform/"$ws"/*.auto.tfvars.json; do
        [[ -e "$f" ]] && cp -a "$f" "$STATE_DIR/$f"
    done
done
chown -R "$SVC_USER:$SVC_GROUP" "$STATE_DIR"

# Units: point at the state dir, and let them write only there (plus their other paths).
for u in "${UNITS[@]}"; do
    rw="$(systemctl show -p ReadWritePaths --value "$u" | tr ' ' '\n' | grep -vx "$INSTALL_DIR" | grep -v '^$' || true)"
    mkdir -p "/etc/systemd/system/$u.service.d"
    {
        echo "# Written by installer/migrate-state-dir.sh: code in $INSTALL_DIR is read-only."
        echo "[Service]"
        echo "Environment=PERIMETER_STATE_DIR=$STATE_DIR"
        echo "ReadWritePaths="
        for p in $rw "$STATE_DIR"; do echo "ReadWritePaths=$p"; done
    } > "/etc/systemd/system/$u.service.d/50-state-dir.conf"
    ok "$u: drop-in 50-state-dir.conf"
done

# certbot compose files: repoint the certificate volumes at the state dir.
COMPOSE_DIR="${DOCKER_COMPOSE_DIR:-$(getent passwd "$SVC_USER" | cut -d: -f6)/docker}"
if [[ -n "$OLD_CERTS" && -d "$COMPOSE_DIR" ]]; then
    while IFS= read -r f; do
        sed -i.pre-state-dir "s#$OLD_CERTS#$STATE_DIR/certificates#g" "$f" && ok "repointed $f (backup: $f.pre-state-dir)"
    done < <(grep -rl --include='docker-compose.yml' -F "$OLD_CERTS" "$COMPOSE_DIR" || true)
fi

# Code tree: root-owned; secrets readable (not writable) by the service's group.
chown -R root:root "$INSTALL_DIR"     # -R without -L: symlinks themselves, never their targets
[[ -d secrets ]] && chown -R "root:$SVC_GROUP" secrets && chmod 0750 secrets && find secrets -type f -exec chmod 0640 {} +
[[ -f .sops.yaml ]] && chown "root:$SVC_GROUP" .sops.yaml && chmod 0640 .sops.yaml
ok "code tree root:root; secrets root:$SVC_GROUP"
# Root pulls now; it has no GitHub SSH key, and the repo is public.
remote="$(git remote get-url origin)"
if [[ "$remote" == git@github.com:* ]]; then
    git remote set-url origin "https://github.com/${remote#git@github.com:}"
    ok "origin → $(git remote get-url origin)"
fi
PY="$INSTALL_DIR/venv/bin/python3"; [[ -x "$PY" ]] || PY=python3
(umask 022; "$PY" -m compileall -q "$INSTALL_DIR" >/dev/null 2>&1) && ok "bytecode compiled"

systemctl daemon-reload
systemctl start "${UNITS[@]}"
sleep 4
for u in "${UNITS[@]}"; do systemctl is-active --quiet "$u" && ok "$u active" || die "$u failed to start — see journalctl -u $u (rollback below)"; done
PORT="$(systemctl show -p Environment --value perimeter | tr ' ' '\n' | sed -n 's/^FLASK_PORT=//p')"
curl -sf "http://127.0.0.1:${PORT:-8080}/api/version" >/dev/null && ok "app answers on loopback" || info "app did not answer yet — check journalctl -u perimeter"

cat <<EOF

  Migrated. Code: $INSTALL_DIR (root-owned). State: $STATE_DIR ($SVC_USER).
  Deploy from now on:  sudo git -C $INSTALL_DIR pull && sudo bash $INSTALL_DIR/installer/upgrade.sh
  The old runtime files are still in $INSTALL_DIR (now root-owned) as a backup.

  Rollback:
    sudo systemctl stop ${UNITS[*]}
    sudo rm /etc/systemd/system/{perimeter,perimeter-worker}.service.d/50-state-dir.conf
    sudo chown -R $SVC_USER:$SVC_GROUP $INSTALL_DIR
    (certbot) restore each docker-compose.yml from its .pre-state-dir backup
    sudo systemctl daemon-reload && sudo systemctl start ${UNITS[*]}
EOF
