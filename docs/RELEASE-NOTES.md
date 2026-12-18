# Perimeter release notes

## v3.4.0 — December 18, 2026: security and reliability update

This update closes a set of security gaps found in a full review of Perimeter, makes long-running jobs and
scheduled updates safer, and changes how Perimeter is laid out on disk so that a compromised web app can no
longer tamper with Perimeter itself. Most of it works automatically after you upgrade. A few things need a
one-time step from you; they are listed first.

---

### Before you upgrade: what you need to do

**1. If you cloned Perimeter before December 18, reset your copy.**
The public repository's history was rewritten to remove personal email addresses. The files are identical,
but a normal `git pull` will refuse. Run this once, in your install folder, as the user that owns it:

```
git fetch && git reset --keep origin/main
```

**2. Lock the web interface down to your reverse proxy.** *(strongly recommended)*
Perimeter has no login screen of its own; it relies on your reverse proxy (for example Traefik with an
authentication step) to decide who gets in. Until now, anyone on your network who connected to port 8080
directly could skip that step. You can now tell Perimeter which machines are allowed to talk to it directly —
normally just your reverse proxy. Everyone else gets "Forbidden".

```
sudo systemctl edit perimeter
```

Add these lines (use your reverse proxy's IP addresses; separate several with commas, ranges like
`10.0.0.0/29` work too):

```
[Service]
Environment=PERIMETER_ALLOWED_SOURCES=10.0.0.25,10.0.0.26
```

Then `sudo systemctl restart perimeter`. If you leave this unset, Perimeter behaves as before and accepts
connections from anywhere. New installs ask for these addresses during setup.

> Tip: if something that used to reach Perimeter stops working (an uptime monitor, for example), check
> `journalctl -u perimeter | grep blocked` to see which address was refused, and add it to the list.

**3. Check that scheduled updates are actually running.**
Installs created with the setup wizard were missing a setting, so **scheduled node updates and the
alerting heartbeat check never ran**. Check yours:

```
systemctl cat perimeter-worker | grep -- --beat
```

If that prints nothing, run `sudo systemctl edit --full perimeter-worker`, add `--beat` after `worker` on the
`ExecStart=` line, save, and restart the worker. New installs include it.

**4. Recommended: move to the new on-disk layout.** *(see "Perimeter now protects its own files" below)*

```
sudo bash /opt/perimeter/installer/migrate-state-dir.sh --check    # dry run, changes nothing
sudo bash /opt/perimeter/installer/migrate-state-dir.sh            # the real move
```

After this, update Perimeter with `sudo git -C /opt/perimeter pull` followed by
`sudo systemctl restart perimeter perimeter-worker`.

---

### Perimeter now protects its own files

Perimeter's program files can now be owned by the system administrator (root) and be read-only to Perimeter
itself, while everything Perimeter needs to write — your VM list, protection settings, inventory,
certificates, logs, update history and Terraform state — lives in a separate data folder,
`/var/lib/perimeter`.

Why it matters: if someone ever managed to take over the Perimeter web app, they still couldn't change
Perimeter's own code, and they couldn't plant something for an administrator to run the next time they
upgrade. It also makes backups simpler: back up `/var/lib/perimeter`.

- **New installs** use this layout automatically.
- **Existing installs** keep working exactly as before until you run the move script (step 4 above). The
  script copies your data rather than moving it, checks that your Terraform state reads exactly the same from
  the new place before switching anything, and prints the steps to undo it. Your old files stay where they
  were as a backup until you delete them.
- If you use the certificate feature, the script also updates your certbot Docker Compose files to point at
  the new certificate folder (it keeps a backup of each file).

### Security fixes

- **Direct access to the web interface can be restricted** to your reverse proxy (step 2 above).
- **The vThunder setup no longer exposes your SSH keys.** While a vThunder was being set up, Perimeter
  briefly shared the whole folder holding its SSH public key — which also held private keys — with your
  network. It now shares only the one public key.
- **Certificate requests can no longer be used to write files elsewhere or inject commands.** Certificate
  names must be real domain names within your configured domains, and playbook names are checked. Generating a
  certificate playbook can no longer overwrite Perimeter's built-in playbooks (such as the update playbooks).
- **Passwords are no longer visible to other users on the Perimeter server.** The vThunder admin password and
  the Linux admin password used during template refreshes were briefly visible in the server's process list;
  they are now passed privately.
- **The Discord alert link is no longer written to the logs** if a notification fails to send (the link
  contains a secret).
- **Names coming from vThunders and Proxmox are shown safely** in the interface, so a crafted name can't run
  code in your browser.
- **Names you type for DNS records, load balancer VIPs and partitions can't be used to reach other settings**
  on Pi-hole or the vThunder.
- **The audit log is harder to fake.** More actions are recorded (creating and deleting VIPs, cancelling tasks,
  pausing schedules), each entry now notes which machine the request came from, and logged text can no longer
  be crafted to look like a separate log entry.
- **The installer is safer.** Tools it downloads are checked against known fingerprints, secret files are never
  readable by other users (not even briefly), and the upgrade script no longer runs files that Perimeter's own
  account could have changed.
- **Only the real Renovate bot's pull requests** are treated as dependency updates on the Updates page.

### Safer VM management and jobs

- **VM protection can't be lost.** Turning protection on for a VM could be undone if the VM list refreshed at
  the same moment, or if the settings file was damaged. Changes are now saved safely, and if the file is ever
  damaged, Perimeter refuses to destroy anything until it's fixed rather than treating every VM as unprotected.
- **Template refreshes only clean up after themselves.** A refresh could delete an unrelated VM that happened to
  use the temporary VM number it needed. It now only removes its own leftovers and otherwise stops with a clear
  message.
- **Long jobs really stop at their time limit**, and anything they started stops with them. Node updates may run
  up to six hours.
- **Cancelling a fleet deployment works.** VMs that haven't started are skipped; the one already being built
  finishes (stopping it halfway would leave a half-made VM). The message tells you which happened.
- **Only one update per group at a time — reliably.** A long update could previously lose its "busy" marker and
  let a second update start on the same machines.
- **Updating a group that includes your Kubernetes (k3s) nodes is refused**, for example "production" or
  "all_linux". Kubernetes nodes need the dedicated update that drains and restarts them one at a time; update
  the k8s_linux group on its own. Schedules for such groups are skipped with a log message.
- **Late schedules are skipped instead of running at the wrong hour.** If Perimeter was down or busy and a
  scheduled update is more than an hour late, it waits for the next window rather than patching and rebooting
  machines at an unexpected time.
- **Live job output no longer hangs** forever if a job never finishes or you close the page.

### New options

- **"Include dotfiles" when creating a Linux VM.** If you use a personal shell configuration repository, set
  `PERIMETER_DOTFILES_REPO` for the worker (and optionally `PERIMETER_DOTFILES_VERSION` to pin a version), for
  example with `sudo systemctl edit perimeter-worker`. Each new Linux VM then gets your dotfiles, the zsh shell
  and the oh-my-posh prompt — unless you untick the new box, in which case it keeps the standard bash shell.
  If you don't set a repository, no dotfiles are installed (previously a fixed personal repository was used).
- **Alerting watchdog.** If your Kubernetes alerting pipeline (Alertmanager) stops sending its regular "still
  alive" signal, Perimeter can notify you on Discord, and tells you again when it recovers. It stays off until
  you add the two settings it needs.
- **Protected workloads on the Updates page.** Dependency updates that touch workloads you mark as stateful
  (databases and the like) are flagged so you don't merge them casually.

### Other improvements

- The VM list loads faster: Perimeter now asks Proxmox about all VMs at once instead of one at a time.
- The certificate e-mail address now comes from your settings (`CERTBOT_EMAIL`); there is no built-in default.
- The syntax-highlighting library used by the Ansible view is verified each time it loads.
- New Linux VMs that include dotfiles now actually get the oh-my-posh prompt (it was never installed before).

### Removed

- Four Grafana panels (Active Operations, VM Provisioning, Playbook Runs, Template Refreshes) and the five
  metrics behind them were removed: they were recorded in a place Prometheus never read, so they always showed
  nothing.
  Re-import `grafana/perimeter-dashboard.json` if you use the dashboard.
- The vThunder certificate upload helper no longer accepts the password on the command line. If you run it by
  hand, set `VTH_PASSWORD` instead.
