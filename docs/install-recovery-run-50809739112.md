# Installation recovery — run 50809739112 (job 156804516540)

Recovery of the SNO install dispatched 2026-12-21 from sha `05576ee`.
The install eventually succeeded (`Run SNO install` 15:36:28Z); the job
still failed at the first Day-2 step (`Apply critical operator-install
manifests`). Both failures had different root causes, both in workflow
code — this document records the diagnosis, the live recovery, and the
fixes wired in.

## Timeline (UTC)

| Time | Event |
|---|---|
| 13:20 | `workflow_dispatch` run 50809739112 starts (sha `05576ee`) |
| 13:22 | `agent create image` — infra-env `3aa4c767-…` written to `.openshift_install_state.json` |
| 13:31 | `wait-for install-complete` attempt 1 starts |
| 13:37 | Agent Rest API initialized; host `master-0` ready |
| 13:48 | Install stage: `Waiting for bootkube` |
| 13:57 | `Writing image to disk: 100%` |
| ~13:58–14:03 | Node reboots and boots the **agent ISO again**, not the installed disk |
| 14:05:49–14:28:00 | Runner `wait-for` 404-loops on cluster `13d1e08a-…` (655 hits, `v2GetClusterNotFound`) |
| 14:05:54 | Fresh assisted-service DB creates cluster `8d66fc80-…` (from node `192.168.1.133`) |
| ~14:57 | Live fix: iDRAC `Continuous`/`Hdd` boot override + virtual media ejected (`inserted: True → False`) |
| ~15:00 | Node reboots and boots the **installed disk** (`NO-LIVEISO` in `/proc/cmdline`) |
| 15:04 | `Bootstrap is complete`; attempt 2 reconciles cluster operators |
| 15:36:28 | `Run SNO install` **success** |
| 15:38:35–15:39:22 | `Apply critical operator-install manifests` **fails**: `oc` reports `Missing or incomplete configuration info` on every retry |

## Root cause 1 — post-install reboot re-enters the ISO

The iDRAC boot order is

```
Optical.iDRACVirtual.1-1, HardDisk.List.1-1, NIC.Integrated.1-1-1, Floppy.iDRACVirtual.1-1
```

`cmd_deploy` sets only a **one-time** (`BootSourceOverrideEnabled=Once`)
VirtualCD boot, which the ISO boot consumes. The ISO stayed attached,
so the installer's post-image-write reboot fell back to the default
order and booted the CD. Every ISO boot starts a fresh assisted-service
with an empty `/data`: a new cluster id appears, the old one vanishes,
and the install restarts from scratch.

A second, runner-side effect compounded it: `wait-for` resolves the
cluster id from the infra-env id in the state file, then caches the
cluster id **in memory only** (the state file contains the infra-env id
`3aa4c767-…` and no cluster id). After the reboot, the cached id
`13d1e08a-…` no longer existed in any DB, so attempt 1 polled a dead id
for ~90 minutes until the attempt expired — even though the node was
installing a perfectly good new cluster.

The standard Redfish boot override is not honoured by this iDRAC:
`PATCH` to `Continuous`/`Hdd` read back correctly but was ignored at
boot (override mode stuck at `Legacy`). sushy's Dell OEM config-import
channel only supports CD/Floppy targets, not disk. **Ejecting the
virtual media is the only channel proven to make reboots boot disk.**

## Live recovery (no re-dispatch)

1. Confirmed the loop from both sides: runner log 404-loop on
   `13d1e08a`, node journal showing fresh cluster creation, `service`
   container DB containing only the new cluster.
2. Set `BootSourceOverrideEnabled=Continuous`,
   `BootSourceOverrideTarget=Hdd`, `BootSourceOverrideMode=UEFI`
   (defense in depth; not honoured alone).
3. Ejected the virtual media with the repo's sushy path while the node
   ran the live ISO (iDRAC is independent of node power):
   `require_cd(manager).eject_media()` → `inserted: False`.
4. The current cycle's next reboot booted the installed disk
   (`grep coreos.liveiso /proc/cmdline` empty), bootstrap-in-place
   continued, and `wait-for` attempt 2 (fresh process → re-resolves
   cluster by infra-env id) completed the install.

## Workflow fixes wired in

1. **`cmd_set_boot_disk_after_iso`** (commit `14cfb2c`): new install
   step between `deploy` and `wait-for`. Waits until the agent API
   answers on the rendezvous IP (one-time CD boot consumed, ISO running
   from RAM), then ejects the virtual media and sets the persistent
   `Continuous`/`Hdd` override as a second guard. `cmd_deploy` clears
   the override before its one-time CD boot so the next run's ISO boot
   is unaffected. See `docs/iso-reboot-loop-boot-order.md`.
2. **`_run_wait_for_install_complete`** watchdog: `cmd_wait_install`
   now runs `wait-for` under a supervisor that counts
   `Unable to retrieve cluster metadata … [404]` lines incrementally in
   `.openshift_install.log`. At `INSTALL_WAIT_STALE_CLUSTER_404S`
   (default 20) with the agent API reachable, it terminates the
   process and restarts it, so a fresh process re-resolves the cluster
   by infra-env id. Covers reboots the eject cannot prevent. Set to `0`
   to disable.
3. **`scripts/apply-operator-install.sh`**: `KUBECONFIG` was assigned
   but never `export`ed (see below). Now exported, passed explicitly
   via `--kubeconfig=`, and validated (`oc config view --minify`) up
   front so a bad kubeconfig fails fast instead of burning 5 retries.

## Root cause 2 — Day-2 `oc` had no kubeconfig

`Apply critical operator-install manifests` ran
`./scripts/apply-operator-install.sh --phase1-only`. The script derived
`KUBECONFIG` from the workflow's `KUBECONFIG_PATH`
(`${github.workspace}/workdir/auth/kubeconfig`) but assigned it as a
**shell-local variable, without `export`**. The guard
`: "${KUBECONFIG:?}"` passed in the shell, but child `oc` processes
never saw it and fell back to `~/.kube/config` on the runner — a
106-byte empty stub (`clusters: null`, `contexts: null`,
`current-context: ""`, dated 2024). Every `oc apply` therefore failed
with `Missing or incomplete configuration info`. Phase 2 would have
failed identically.

The kubeconfig itself was fine: `workdir/auth/kubeconfig` (12204 bytes,
written 15:35:50Z) has a complete `admin` context, and the preceding
steps passed because they used `--kubeconfig="${KUBECONFIG_PATH}"`
explicitly. This was proven on the runner by reproduction: with
`KUBECONFIG`/`KUBECONFIG_PATH` unset, `oc apply` gives the exact pasted
error; with `KUBECONFIG` exported, a dry-run apply succeeds.

## Current state

- Cluster is installed and healthy: OCP 5.0.2, all clusteroperators
  `Available`, API ready.
- Day-2 manifests were **never applied** (`oc get subscriptions -A` →
  `No resources found`).
- Do **not** re-dispatch the full workflow to finish Day-2: it rebuilds
  the ISO and redeploys the node. Complete Day-2 manually from the
  runner checkout (with the fixed script) in workflow order:

  ```bash
  export KUBECONFIG=/home/rock/actions-runner/_work/.../workdir/auth/kubeconfig
  ./scripts/apply-operator-install.sh --phase1-only
  ./.venv/bin/python3 scripts/apply_operator_config.py --kubeconfig="$KUBECONFIG"
  ./scripts/apply-operator-install.sh --phase2-only
  ./.venv/bin/python3 scripts/apply_operator_config.py --kubeconfig="$KUBECONFIG" --approve-only
  oc apply --kubeconfig="$KUBECONFIG" -k abi-master-0/extra-manifests/node-exporter-zoneinfo/
  ```

  (The next full workflow dispatch will exercise the eject + stale-cluster
  watchdog fixes end-to-end.)

## Verification

- `pytest test_idrac_sushy.py` — 123 passed.
- `make lint` — same 9 pre-existing findings as baseline (only line
  numbers shifted).
- Fixed `apply-operator-install.sh` exercised on the runner with a
  logging `oc` shim and only `KUBECONFIG_PATH` set: every `apply` now
  carries `--kubeconfig=…`; with neither variable set it fails fast
  with the `Set KUBECONFIG or KUBECONFIG_PATH` message.
