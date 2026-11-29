# Talos Workload Isolation Plan

> Status: not started. Pick up after the Talos v1.14.7 upgrade (#728) has rolled out to all three nodes.
> Config: `talos/all/70-security.yaml` (`SecurityProfileConfig`, currently `workloadIsolation: false`)

## Background

Talos 1.14 can run CRI, the kubelet and every pod inside a separate PID and mount namespace owned by the `sandboxd` service, instead of sharing `machined`'s namespaces. New 1.14 clusters get this by default. Upgraded clusters such as this one don't, until a `SecurityProfileConfig` sets `workloadIsolation: true`. The network namespace is not separated.

We enabled it in #450 (`36729bff`) and reverted it the same day (`b0ac7945`, 2026-09-24). Neither commit records the actual failure. The only record is the comment in `70-security.yaml`, which names node-exporter and democratic-csi/iSCSI. Write the failure down this time (see [Recording results](#recording-results)).

Upstream status as of 2026-11-29:

- Talos v1.14.5–v1.14.7 contain no changes to `sandboxd`, iSCSI or how pods reach host namespaces.
- The only `sandboxd` bug we found, a CRI restart loop on every boot ([siderolabs/talos#14374](https://github.com/siderolabs/talos/issues/14374)), was fixed in v1.14.2 (`c7e25249`).
- democratic-csi's Talos install notes date from Talos v1.1 and prescribe `hostPID` + `nsenter`, the setup we run. They say nothing about workload isolation.
- No public repo on GitHub runs democratic-csi with `workloadIsolation: true`.

## Why democratic-csi breaks: the `nsenter` strategy

The node plugin runs `iscsiadm` through the wrapper at [`docker/iscsiadm`](https://github.com/democratic-csi/democratic-csi/blob/master/docker/iscsiadm). Our HelmRelease (`kubernetes/apps/kube-system/democratic-csi/app/helmrelease.yaml`) sets:

```yaml
node:
    hostPID: true
    driver:
        extraEnv:
            - name: ISCSIADM_HOST_STRATEGY
              value: nsenter
            - name: ISCSIADM_HOST_PATH
              value: /usr/local/sbin/iscsiadm
```

With `nsenter`, the wrapper does **not** enter PID 1. It runs `pgrep --exact --oldest iscsid` and enters that process's mount and network namespaces. `hostPID: true` exists only so the pod can see `iscsid`.

`iscsid` is a service of the `iscsi-tools` system extension, so it runs **outside** the sandbox. Under isolation, a `hostPID` pod sees the sandbox's PID namespace, `pgrep` finds nothing, and the wrapper fails with `failed to find iscsid pid for nsenter`. This is the same reason Talos gives for the in-tree iSCSI plugin breaking.

Talos's 1.14 notes say CSI node plugins are "unaffected by the sandbox" and name democratic-csi. That's true of the driver, but not of the `nsenter` strategy.

## Why the `chroot` strategy should work

democratic-csi recommended `nsenter` on Talos because of [siderolabs/extensions#38](https://github.com/siderolabs/extensions/issues/38#issuecomment-1125403043) (2022). At the time, `iscsid` ran with a private `/etc/iscsi` under `/system/extension`, so a `chroot` into the host root found no node database. That's no longer true:

- **Shared state is on the host now.** The current extension service ([`iscsid.yaml`](https://github.com/siderolabs/extensions/blob/main/storage/iscsi-tools/iscsid.yaml)) bind-mounts the host's `/etc/iscsi`, `/var/lib/iscsi` and `/run/lock/iscsi`, and its binaries and libs live in the host's `/usr/local`.
- **The connection doesn't depend on the PID namespace.** `iscsiadm` talks to `iscsid` over an abstract Unix socket, which is scoped to the network namespace. Isolation leaves the network namespace alone, and the democratic-csi node pod is `hostNetwork: true`.
- **No `env` binary needed.** The `chroot` branch runs an absolute `ISCSIADM_HOST_PATH` directly (`chroot /host /usr/local/sbin/iscsiadm`). Talos has no `/usr/bin/env`, which is why synology-csi's `chroot /host /usr/bin/env … iscsiadm` fails on Talos. democratic-csi's path avoids that.
- **No `hostPID` needed.** `chroot` doesn't look up PIDs, so `hostPID` can be dropped.

Read-only test from `democratic-csi-node-9qh7h` on `aurinax`, 2026-11-29, isolation off:

```sh
chroot /host /usr/local/sbin/iscsiadm -m session   # 20 sessions, same as the nsenter path
chroot /host /usr/local/sbin/iscsiadm -m node      # 20 node records
```

Under `/host`: `/usr/local/sbin/iscsiadm`, `/usr/local/lib`, `/etc/iscsi/initiatorname.iscsi`, `/var/lib/iscsi` and `/run/lock/iscsi` are present. `/usr/bin/env` is missing.

## Open risks

| Risk                            | Why it matters                                                                                                                                                                                                                                                                                                | Mitigation                                                                                                            |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `/host` view inside the sandbox | Under isolation, the node pod's `hostPath: /` comes from the sandbox's mount namespace. We expect it to show the same `/usr/local`, `/etc/iscsi` and `/var/lib/iscsi`, but haven't verified it.                                                                                                               | Check on the canary node before anything else (step 3).                                                               |
| Write path untested             | Only `-m session` and `-m node` were run. Login, logout and node-record writes haven't been exercised through `chroot`.                                                                                                                                                                                       | Test PVC attach and detach in step 1, while isolation is still off.                                                   |
| In-tree NFS                     | About 30 workloads use in-tree `nfs:` volumes: the media stack, every volsync mover, kopia. Talos says in-tree plugins that need host daemons don't work under isolation. We mount NFS **v4.2**, which needs no `rpcbind` or `statd`, so it should work. In-tree plugins "may be removed in a later release". | Check NFS mounts on the canary. Longer term, consider `csi-driver-nfs`.                                               |
| node-exporter                   | It uses `hostPID` and host mounts, and `70-security.yaml` names it. It was reworked for the chart v6 upgrade (`3aee59f1`).                                                                                                                                                                                    | Check that its metrics are complete on the canary.                                                                    |
| Pod bounce                      | Applying isolation restarts CRI, the kubelet and every pod on the node live, without a reboot.                                                                                                                                                                                                                | Roll one node at a time. Keep `talosctl reboot --mode powercycle` ready, because kexec reboots hang on this hardware. |

## Plan

### 1. Switch democratic-csi to `chroot` (isolation still off)

This is low risk and useful on its own. It only affects new `iscsiadm` calls; existing mounts aren't touched.

```yaml
node:
    hostPID: true # keep for now, drop in step 2
    driver:
        extraEnv:
            - name: ISCSIADM_HOST_STRATEGY
              value: chroot
            - name: ISCSIADM_HOST_PATH
              value: /usr/local/sbin/iscsiadm
```

Check:

- [ ] For each node, schedule a test PVC on it with `nodeName`. Write data, delete the pod, reattach, and confirm the data is still there.
- [ ] Delete the PVC. The iSCSI session logs out, and its node record is removed from `chroot /host /usr/local/sbin/iscsiadm -m node`.
- [ ] Restart a real iSCSI-backed workload and confirm it remounts.
- [ ] `iscsiadm -m session` and `-m node` agree from both strategies, the old `nsenter` wrapper and `chroot`.

### 2. Drop `hostPID`

Set `node.hostPID: false` and repeat the checks from step 1.

### 3. Canary isolation on one node

Do this the way #450 did. On a branch, set `workloadIsolation: true` in `talos/all/70-security.yaml`. Apply it to **one** node only with `just talos apply-node miirym auto`, which shows a diff and asks first. Don't run `just talos apply`, which would hit every node. The other nodes keep the old config until they get their own `apply-node`.

- [ ] `talosctl -n <node> logs sandboxd` is healthy, and CRI doesn't restart-loop.
- [ ] From the node pod: `/host/usr/local/sbin/iscsiadm` exists, and `chroot /host /usr/local/sbin/iscsiadm -m session` shows that node's sessions.
- [ ] A test PVC attaches, detaches and reattaches on the canary.
- [ ] iSCSI-backed pods that bounced onto the canary come back with their volumes.
- [ ] NFS pods on the canary remount. Check `talosctl -n <node> read /proc/mounts | grep nfs4`.
- [ ] node-exporter on the canary reports filesystem, network and process metrics.
- [ ] No new `HubblePolicyDenied` or `KubePodCrashLooping` alerts for pods on the canary.

### 4. Roll out

Run `just talos apply-node` on `palarandusk`, then on `aurinax`, doing the step 3 checks on each. Then merge the branch with an updated comment in `70-security.yaml`. To roll back a node, set the value back to `false` and run `apply-node` on that node.

## Recording results

Whatever happens, add the result here before reverting. Include the exact error, the pod, the node and the Talos version. Also update the comment in `70-security.yaml`.

| Date       | Step                                 | Node    | Result                                              |
| ---------- | ------------------------------------ | ------- | --------------------------------------------------- |
| 2026-09-24 | Enable (#450), reverted (`b0ac7945`) | all     | Failure not recorded                                |
| 2026-11-29 | Read-only `chroot` test              | aurinax | 20 sessions and 20 node records, matching `nsenter` |

## References

- Talos 1.14 notes on workload isolation and in-tree plugin deprecation: [What's new in Talos 1.14](https://docs.siderolabs.com/talos/v1.14/getting-started/what's-new-in-talos)
- [`SecurityProfileConfig` reference](https://docs.siderolabs.com/talos/v1.14/reference/configuration/runtime/securityprofileconfig)
- democratic-csi [`docker/iscsiadm`](https://github.com/democratic-csi/democratic-csi/blob/master/docker/iscsiadm) wrapper and README Talos section
- [siderolabs/extensions `iscsi-tools`](https://github.com/siderolabs/extensions/tree/main/storage/iscsi-tools)
