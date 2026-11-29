# Ansible — Infrastructure Configuration

Declarative configuration for infrastructure that lives outside
the Kubernetes cluster.

## Playbooks

| Playbook                  | Target                        | Description                                                                                |
| ------------------------- | ----------------------------- | ------------------------------------------------------------------------------------------ |
| `truenas-configure.yml`   | HL8 NAS (TrueNAS SCALE 25.10) | Full NAS config via [arensb.truenas](https://github.com/arensb/ansible-truenas) + `midclt` |
| `backblaze-configure.yml` | Backblaze B2 (S3 API)         | Bucket versioning + lifecycle rules for offsite backups                                    |

---

## Backblaze B2

Manages the B2 buckets used by TrueNAS Cloud Sync for offsite backups. Runs
locally against B2's S3-compatible API. The legacy `sp3nx0r-truenas` bucket is
retired and is not used by new Cloud Sync tasks.

### What it configures

| Bucket                           | Noncurrent version expiration | Purpose                                 |
| -------------------------------- | ----------------------------- | --------------------------------------- |
| `sp3nx0r-backups-workstation`    | 3 days                        | Workstation mirrors and Git bundles     |
| `sp3nx0r-backups-archive`        | 90 days                       | Low-churn archive data                  |
| `sp3nx0r-backups-truenas-config` | 90 days                       | TrueNAS config database and secret seed |
| `sp3nx0r-homelab`                | 30 days                       | Kubernetes NFS exports                  |
| `sp3nx0r-homelab-kopia`          | 1 day                         | Kopia repository; Kopia owns retention  |
| `sp3nx0r-media`                  | 1 day                         | Media library                           |

Versioning is enabled on every bucket so lifecycle rules can expire noncurrent
versions. Incomplete multipart uploads are aborted after 7 days.

### Secrets

B2 application key credentials are stored in
`inventory/group_vars/backblaze/secrets.sops.yml`:

| Variable               | Purpose                   |
| ---------------------- | ------------------------- |
| `b2_access_key_id`     | B2 application key ID     |
| `b2_secret_access_key` | B2 application key secret |

Generate a B2 application key that can manage all backup buckets:

1. Log into Backblaze → App Keys → Add a New Application Key
2. Leave bucket restriction unset, or create separate keys per bucket if you also split the Ansible inventory
3. Allow: `listBuckets`, `readBuckets`, `writeBuckets`, `listFiles`, `readFiles`, `writeFiles`
4. Decrypt and update the secrets file:
    ```bash
    sops ansible/inventory/group_vars/backblaze/secrets.sops.yml
    ```

### Usage

```bash
task ansible:backblaze              # apply
task ansible:backblaze:dry-run      # check mode
task ansible:backblaze -- --tags versioning   # just versioning
task ansible:backblaze -- --tags lifecycle    # just lifecycle rules
```

### Purge previous versions

Use `backblaze-purge-versions.yml` for one-off cleanup of noncurrent object
versions under a bucket prefix. It is dry-run by default and requires an
explicit bucket and prefix:

```bash
task ansible:backblaze:purge-versions -- -e b2_target_bucket=sp3nx0r-media -e b2_purge_prefix=downloads/qbittorrent
task ansible:backblaze:purge-versions -- -e b2_target_bucket=sp3nx0r-media -e b2_purge_prefix=downloads/qbittorrent -e b2_purge_dry_run=false
```

Delete markers are not removed unless requested:

```bash
task ansible:backblaze:purge-versions -- \
  -e b2_target_bucket=sp3nx0r-media \
  -e b2_purge_prefix=downloads/qbittorrent \
  -e b2_purge_delete_markers=true \
  -e b2_purge_dry_run=false
```

### Delete a prefix completely

Use `backblaze-delete-prefix.yml` when you want to remove a bucket path
entirely, including current versions, previous versions, and delete markers.
It is dry-run by default and requires an explicit bucket and prefix:

```bash
task ansible:backblaze:delete-prefix -- -e b2_target_bucket=sp3nx0r-backups-workstation -e b2_delete_prefix=workstations/vassago
task ansible:backblaze:delete-prefix -- -e b2_target_bucket=sp3nx0r-backups-workstation -e b2_delete_prefix=workstations/vassago -e b2_delete_dry_run=false
```

---

## TrueNAS HL8 NAS

Declarative configuration for the HL8 NAS running TrueNAS SCALE 25.10 using the
[arensb.truenas](https://github.com/arensb/ansible-truenas) Ansible collection
and direct `midclt` API calls for features the collection doesn't cover.

## What Ansible manages

| Tag                 | What it configures                                                                                                                                                                                                                                  |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `system`            | Hostname, domain, timezone (`America/Chicago`), console messages, usage collection, console password                                                                                                                                                |
| `network`           | Static IPv4 address, gateway and nameservers (`truenas_ipv4_*`). Interface changes commit with a 60 s automatic rollback unless the play checks in over a fresh connection                                                                          |
| `ntp`               | Cloudflare NTP servers (`162.159.200.1`, `162.159.200.123`)                                                                                                                                                                                         |
| `sysctl`            | Security hardening (rp_filter, ICMP, syncookies) + 10GbE/NFS performance (BBR, socket buffers, sunrpc slots)                                                                                                                                        |
| `users`             | Admin and service accounts — SSH keys, sudo, group membership for RBAC                                                                                                                                                                              |
| `services`          | NFS, SSH, iSCSI. NFS and iSCSI run but don't autostart: their datasets are locked at boot, so `just ansible nas-unlock` starts them                                                                                                                 |
| `datasets`          | ZFS dataset creation + properties (compression, recordsize, atime, sync)                                                                                                                                                                            |
| `nfs`               | NFS exports for Kubernetes PVs, media, and backups. Only the k8s nodes (`truenas_k8s_node_ips`) are allowed; `networks` is forced empty                                                                                                             |
| `iscsi`, `firewall` | iSCSI portal bound to the NAS address, plus an nftables table (`inet homelab`, reapplied by a boot init script) that drops port 3260 (IPv4 and IPv6) from anything but the k8s nodes. `nas-unlock` refuses to start iSCSI unless that table is live |
| `snapshots`         | Periodic ZFS snapshot tasks                                                                                                                                                                                                                         |
| `smart`             | SMART test schedules (via cron — TrueNAS 25.10 removed the `smart.test` API)                                                                                                                                                                        |
| `scrub`             | Pool scrub task                                                                                                                                                                                                                                     |
| `ups`               | CyberPower CP1500PFCLCD as NUT master (port 3493 for Talos clients)                                                                                                                                                                                 |

### Network access

NFS and iSCSI accept only the k8s node IPs in `truenas_k8s_node_ips`
(`host_vars/hl8/vars.yml`). If a node's IP changes, or a node is added, update
that list and run `just ansible nas --tags nfs,iscsi`. Otherwise the node can't
mount volumes.

iSCSI has no CHAP, so the firewall is the access control. TrueNAS has no input
firewall of its own; the nftables table lives beside Docker's and is reapplied by
the `homelab: iSCSI firewall` init script. To roll back in an emergency:
`sudo nft delete table inet homelab` on the NAS. It comes back at the next boot or
Ansible run.

## What requires manual setup (one-time)

1. **Install TrueNAS SCALE** on the HL8
2. **Create pool** — Storage → Create Pool
    - Phase 1: `tank`, RAIDZ1, all 5×4TB disks
    - Phase 2: `tank`, 2× RAIDZ2 vdevs, 4 disks each
3. **Enable SSH** — System → Services → SSH → enable + start
4. **Create `truenas_admin` user** in UI with:
    - Your SSH public key
    - Passwordless sudo (`ALL`) — set via Credentials → Users → truenas_admin → Allowed sudo commands with no password → `ALL`
    - Ansible manages this user afterward
5. **Plug UPS USB cable** — CyberPower CP1500PFCLCD USB into the HL8
6. **Create Prometheus API key** — After Ansible adds the `prometheus` user to
   the `truenas_readonly_administrators` group, create the key via SSH:
    ```bash
    ssh truenas_admin@192.168.5.40 \
      "sudo midclt call api_key.create '{\"name\": \"prometheus-exporter\", \"username\": \"prometheus\"}'"
    ```
    Save the returned `key` value into the SOPS-encrypted Kubernetes
    secret at `kubernetes/apps/o11y/truenas-exporter/app/secret.sops.yaml`.
7. **Enable 2FA for the web UI** — Per-user TOTP setup, then global enforcement:
    - Credentials → Users → `truenas_admin` → Edit → Two Factor Authentication → enable, scan QR code, confirm
    - Credentials → 2FA → Enable Two Factor Authentication
    - Leave SSH 2FA disabled (SSH uses key-based auth)

## TODO

- [ ] Configure syslog forwarding to Loki (`system.advanced.update` syslogservers)

## Prerequisites

```bash
# Install everything (uses uv + venv)
just ansible init
```

### SSH access

```bash
# Verify connectivity
ssh truenas_admin@192.168.5.40 'echo ok'
```

The playbook uses the SSH key configured in `vars.yml`. If you need to bootstrap with a different key:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/truenas_ed25519 -C "ansible@truenas"
# Add the public key in TrueNAS UI:
# Credentials → Local Users → truenas_admin → SSH Public Key
```

### Secrets

Sensitive values are stored in `inventory/host_vars/hl8/secrets.sops.yml`,
encrypted with age via SOPS. The file contains:

| Variable                       | Purpose                                  |
| ------------------------------ | ---------------------------------------- |
| `vault_truenas_admin_email`    | Admin user email                         |
| `vault_truenas_domain`         | Domain name                              |
| `vault_truenas_admin_password` | Admin user password                      |
| `vault_truenas_ups_monpwd`     | NUT monitor password (for Talos clients) |

Decryption requires the age key at the repo root (`age.key`) or
`~/.config/sops/age/keys.txt`. The SOPS config (`.sops.yaml`) uses
`encrypted_regex: ^(data|stringData)$` for Kubernetes secrets and
`mac_only_encrypted` for Ansible vars files.

## Usage

```bash
# Full run — configure everything
task ansible:configure

# Run specific sections only
task ansible:configure -- --tags system
task ansible:configure -- --tags ntp
task ansible:configure -- --tags sysctl
task ansible:configure -- --tags users
task ansible:configure -- --tags services
task ansible:configure -- --tags datasets
task ansible:configure -- --tags nfs
task ansible:configure -- --tags snapshots
task ansible:configure -- --tags smart
task ansible:configure -- --tags scrub
task ansible:configure -- --tags ups

# Dry run — see what would change
task ansible:configure:dry-run

# Lint
task ansible:lint
```

## Known quirks

- **`arensb.truenas.user` module** sends `password: ''` on update, which
  TrueNAS 25.x rejects. The playbook uses `midclt call user.create/update`
  directly instead, omitting `password` and `home` from update payloads.
- **SMART tests** are configured as cron jobs (`midclt call cronjob.create`)
  because TrueNAS 25.10 removed the `smart.test` API.
- **UPS driver format** — TrueNAS requires the full `driver$model` string
  (e.g., `usbhid-ups$CP1500EPFCLCD`), not just the driver name. Use
  `midclt call ups.driver_choices` to find valid values.
- **User home directories** — TrueNAS 25.x validates that home paths start
  with `/mnt/` on update. The playbook only sets `home` during user creation,
  not on subsequent updates.

## Phase migration (4TB → 18TB)

When replacing the temporary drives with permanent ones:

1. Back up data to external SSD
2. Destroy pool in TrueNAS UI, swap drives
3. Create new pool: `tank`, 2× RAIDZ2 vdevs (4 disks each)
4. Update `ansible/inventory/host_vars/hl8/vars.yml`:
    ```yaml
    truenas_phase: phase2
    ```
5. Re-run the playbook:
    ```bash
    task ansible:configure
    ```

This creates the additional Phase 2 datasets (ceph backups, client backups,
VM images) on top of the common set.

## Directory structure

```
ansible/
├── .ansible-lint                        # Lint config (excludes secrets.sops.yml)
├── .venv/                               # Python virtualenv (git-ignored)
├── ansible.cfg                          # Ansible settings + SOPS integration
├── requirements.yml                     # Collection deps
├── inventory/
│   ├── hosts.yml                        # Inventory (hl8, sardior, backblaze localhost)
│   ├── host_vars/
│   │   ├── hl8/                         # TrueNAS vars + secrets.sops.yml
│   │   └── sardior/                     # MS-S1 inference server vars + secrets.sops.yml
│   └── group_vars/
│       └── backblaze/                   # B2 bucket config + secrets.sops.yml
├── playbooks/
│   ├── truenas-configure.yml            # TrueNAS: play + imports of tasks/truenas/ in run order
│   ├── truenas-unlock.yml               # Unlock datasets, start NFS/iSCSI (firewall-guarded)
│   ├── ms-s1-configure.yml              # sardior: main + llama-swap plays, importing tasks/ms-s1/
│   ├── iscsi-restart-pods.yml           # Drain/restore iSCSI workloads around NAS maintenance
│   ├── volsync-*.yml                    # VolSync source reset and cache scrub
│   ├── backblaze-*.yml                  # B2 buckets, prefix delete, version purge
│   ├── tasks/
│   │   ├── truenas/                     # base, access, iscsi, storage, maintenance, tls, backup, ups
│   │   └── ms-s1/                       # os, hardware, ollama, stt, dnd-game, monitoring, validate, llama-swap
│   └── templates/                       # Exporter scripts deployed to sardior
└── README.md
```
