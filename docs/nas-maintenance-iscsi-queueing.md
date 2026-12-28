# NAS Maintenance Without Draining iSCSI Workloads

> Status: Part B done (Nov 2026). Part A applied 2026-12-28 (Talos 1.15.0, rollout steps 1–3); outage test (step 4) pending.

## Goal

Let the cluster wait out a TrueNAS reboot the way it already does for NFS,
instead of scaling down ~51 iSCSI-backed workloads with `just ansible iscsi-drain`
before every upgrade ([runbook-truenas-upgrade.md](runbooks/runbook-truenas-upgrade.md)).

## Why iSCSI volumes go read-only today

Two causes, found in Nov 2026:

1. **The initiator gives up after 120 s.** open-iscsi's
   `node.session.timeo.replacement_timeout` defaults to 120 s, and no
   `/etc/iscsi/iscsid.conf` exists on the Talos nodes (`iscsiadm -m session -P 2`
   shows `Recovery Timeout: 120` on every session). When the target disappears,
   the kernel queues I/O for 120 s, then fails it. ext4 aborts its journal and
   remounts read-only. A reboot plus unlock takes 5–10+ minutes. NFS mounts are
   `hard` (`talos/all/51-etc-files.yaml`) and wait indefinitely, which is why NFS
   self-heals and iSCSI doesn't.
2. **NAS services started before the datasets were unlocked.** NFS and iSCSI
   autostarted at boot while `tank/homelab` (and the zvols under it) were still
   locked. A client that reconnects to a target with missing LUNs, or an export
   that isn't there yet, gets hard errors immediately. A longer timeout can't
   help with that.

Pausing democratic-csi doesn't help either. The CSI driver only provisions,
stages and mounts volumes; the data path is the kernel iSCSI initiator.

## Part B: start NAS services only after unlock (done)

- `ansible/playbooks/truenas-configure.yml`: NFS and iSCSI are `enabled: false`
  (no autostart) but still `state: started`.
- `ansible/playbooks/truenas-unlock.yml`: unlocks datasets if any are locked,
  then starts NFS and iSCSI (restarting them if something had already started
  them). With nothing locked it only ensures both are running.

After a reboot, clients see an unreachable target/server until the unlock, never
a half-present one. Apply with `just ansible nas --tags services`.

## Part A: queue iSCSI I/O through outages

open-iscsi's README (§8.1.3, §8.2) says short timeouts (5–15 s) are for
multipath setups, where dm-multipath does the queueing. Without multipath, set
a long timeout so the iSCSI layer queues I/O itself; its example is `86400`.
`node.session.reopen_max` already defaults to `0` (retry forever).

### Patch

In `talos/all/51-etc-files.yaml` since Dec 2026:

```yaml
---
# Queue iSCSI I/O through NAS outages instead of failing it after the 120s
# default (ext4 then goes read-only). No multipath, so per open-iscsi README §8.2.
apiVersion: v1alpha1
kind: EtcFileConfig
name: iscsi/iscsid.conf
mode: 0o644
contents: |
    node.session.timeo.replacement_timeout = 86400
```

Every other setting keeps its compiled-in default, as it does today without the
file. democratic-csi creates a node record (`iscsiadm -m node -o new`) when it
stages a volume, and new records take their defaults from this file.

### Why it waited for Talos 1.15

Talos ≤ 1.14.7 treats `iscsi/` as a Talos-managed prefix and rejects the
document (`user etc file "iscsi/iscsid.conf" is managed by Talos`; confirmed
with `topf apply --dry-run`). The fix,
[siderolabs/talos#15060](https://github.com/siderolabs/talos/pull/15060)
(commit `ba1142dd`, merged 2026-11-24), shipped in Talos 1.15.0 (cluster upgraded
2026-12-28); `topf apply --dry-run` now accepts the document without a reboot.

Alternatives considered:

- democratic-csi `node-db.*` keys in a StorageClass node-stage secret. Supported
  upstream, but the provisioner records the secret reference in each PV at
  creation and that field is immutable, so it would not reach existing PVs.
- A DaemonSet writing `/sys/class/iscsi_session/*/recovery_tmo`. Works on
  current Talos, but rejected in favour of waiting for the supported config.

### Rollout

1. Add the patch above and run `just talos diff`, then `just talos apply`. It
   only writes a file; no reboot is needed.
2. Existing sessions keep 120 s until they log in again. Either reboot nodes one
   at a time (`talosctl reboot --mode powercycle`), or update live sessions from
   the privileged `csi-driver` container of each democratic-csi node pod (Talos
   has no host shell, so don't wrap this in `nsenter`):

    ```sh
    kubectl -n kube-system exec <democratic-csi-node-pod> -c csi-driver -- sh -c \
      'for s in /sys/class/iscsi_session/session*/recovery_tmo; do echo 86400 > "$s"; done'
    ```

3. Verify on every node:

    ```sh
    kubectl -n kube-system exec <democratic-csi-node-pod> -c csi-driver -- \
      nsenter -t 1 -m -u -i -n -p /usr/local/sbin/iscsiadm -m session -P 2 \
      | grep 'Recovery Timeout' | sort | uniq -c
    # Expected: only "Recovery Timeout: 86400"
    ```

4. Test during a quiet window: stop the TrueNAS iSCSI service for about
   5 minutes (`midclt call service.stop iscsitarget`), then start it again.
   Expect pods to stall and resume, and `ISCSIVolumeReadOnly` not to fire. Keep
   `just ansible iscsi-restart` ready as the rollback.

### Runbook after Part A

Once the test passes, simplify
[runbook-truenas-upgrade.md](runbooks/runbook-truenas-upgrade.md):

1. Suspend Volsync (so backup jobs don't start and hang on the Kopia NFS repo)
   and silence alerts.
2. Upgrade and reboot TrueNAS. Pods doing I/O stall.
3. `just ansible nas-unlock`. Sessions log back in and queued I/O completes.
4. Resume Volsync and check pod health.

Keep `iscsi-drain`/`iscsi-restore` as the fallback for long outages, such as
hardware work.

## Trade-offs

- During an outage, processes doing I/O sit in uninterruptible sleep. Liveness
  probes may restart containers; pod deletions and rollouts hang until the NAS
  returns. Avoid merging Renovate PRs during the window.
- Prometheus, Grafana, Loki and Alertmanager live on iSCSI, so monitoring is
  blind during the outage.
- The kernel logs hung-task warnings after 120 s. They are cosmetic; nothing in
  `talos/all/40-sysctls.yaml` turns them into panics.
- If the NAS stays down longer than the timeout (a day), I/O fails as it does
  today and the read-only recovery runbook applies.
