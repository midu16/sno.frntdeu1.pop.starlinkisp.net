# Post-install reboot re-enters the agent ISO (endless reinstall loop)

## Symptom

- The install writes the image (`Writing image to disk: 100%`), the node
  reboots — and boots the **agent ISO again** instead of the installed
  disk (`/proc/cmdline` still contains `coreos.liveiso=...`).
- Every ISO boot starts a fresh assisted-service with an empty `/data`:
  a new cluster id appears (`POST /api/assisted-install/v2/clusters`),
  the previous cluster id is gone.
- The runner's `openshift-install agent wait-for install-complete` keeps
  polling the cluster id it learned before the reboot and 404-loops
  (`GET /api/assisted-install/v2/clusters/<gone-id>`), until
  `bootstrap process timed out: context deadline exceeded` kills the
  attempt — while the node happily restarts the install from scratch.
- Net effect: the install never finishes; each cycle wastes ~25 min.

## Root cause

Two independent problems stack:

1. **Boot order**: the iDRAC boot order is
   `Optical.iDRACVirtual.1-1, HardDisk.List.1-1, NIC..., Floppy...` —
   the virtual CD wins every reboot while the ISO is attached. The
   deploy only sets a **one-time** (`BootSourceOverrideEnabled=Once`)
   VirtualCD boot, which the ISO boot consumes; the post-install reboot
   then falls back to the default order and re-enters the CD.
2. **The standard Redfish boot override is not honoured by this iDRAC**:
   `PATCH .../Systems/... {"Boot": {"BootSourceOverrideEnabled":
   "Continuous", "BootSourceOverrideTarget": "Hdd"}}` reads back
   correctly but is ignored at boot (the `BootSourceOverrideMode` also
   sticks at `Legacy`). sushy's Dell OEM extension documents the same
   doubt — the OEM config-import channel only supports CD/Floppy
   targets (`ServerBoot.1#FirstBootDevice=VCD-DVD`), not disk.

## Fix (workflow code, `idrac_sushy.py`)

Install step **`Pin boot to disk (after ISO boot)`**
(`cmd_set_boot_disk_after_iso`), between `deploy` and
`wait-for install-complete`:

1. Poll the agent API on the rendezvous IP
   (`http://<node>:8090/api/assisted-install/v2/infra-envs`) until it
   answers — that proves the one-time VirtualCD boot was consumed and
   the ISO is fully running. Fails loudly after `IDRAC_ISO_BOOT_WAIT_SEC`
   (default 900 s) instead of silently skipping the fix.
2. Persistently reorder `BootOrder` so `HardDisk.List` comes first
   (`set_boot_order_disk_first`), and set the `Continuous`/`Hdd`
   Redfish override as a second, best-effort guard (see root cause 2).
   Every later reboot (image write → bootstrap → installed system)
   then boots the installed disk while the ISO stays attached.
3. **Do not eject the virtual media here.** The live ISO serves its
   rootfs through a loop device on the ISO file (`/images/pxeboot/
   rootfs.img on / type erofs (loop1)`); ejecting mid-install detaches
   that loop and uncached execs fail with `fork/exec
   /usr/bin/rpm-ostree: input/output error` (run 50848019706,
   cluster went to `error` at `Installing: bootstrap`). The media is
   ejected only after install-complete, in `cmd_wait_install`
   (`_eject_virtual_media_best_effort`).

`cmd_deploy` clears the persistent override before applying its
one-time VirtualCD boot, so the ISO boot of the next run is unaffected.

## Re-installs cannot boot the ISO (disk-first order + ForceRestart)

Observed 2026-12-24 when re-running the install over the installed hub:

- After the first successful install the persistent boot order is
  **disk-first** (`set_boot_order_disk_first`), so re-installs cannot rely
  on the boot order to pick up the attached VirtualCD.
- The standard Redfish one-time override (`BootSourceOverrideTarget=Cd`)
  is **ignored at boot** by this iDRAC (reads back OK, boots the disk).
- `ForceRestart` is ALSO ignored for staged `ServerBoot.1#BootOnce`
  imports: the warm reset boots the disk-first order. The one-time CD
  boot is honoured on the **power-ON transition only**.

Fix (wired into `cmd_deploy`, 2026-12-24):

1. `import_one_time_virtualcd_boot(manager)` — OEM
   `EID_674_Manager.ImportSystemConfiguration` with an `ImportBuffer` SCP
   (`ServerBoot.1#BootOnce=Enabled` + `ServerBoot.1#FirstBootDevice=VCD-DVD`,
   compact XML, no insignificant whitespace). The iDRAC intermittently
   rejects imports ("Unable to import the SCP from the network share");
   the helper retries and verifies the job message.
2. `power_cycle_for_boot_once(system)` — `ForceOff` → bounded OFF poll →
   `On`, so the staged BootOnce applies. `IDRAC_POWER_OFF_TIMEOUT_SEC` /
   `IDRAC_POWER_OFF_POLL_SEC` / `IDRAC_POWER_CYCLE_GAP_SEC` tune it.
3. Idempotency guards at the top of `cmd_deploy` (disable with
   `IDRAC_DEPLOY_SKIP_IF_UP=0`): skip the whole boot dance when the
   cluster API answers `/readyz` (installed) or the agent API answers on
   `:8090` (install already running) — prevents the ISO from booting over
   a live/in-progress install on re-dispatched runs.
4. `cmd_wait_install` warns when the kubeconfig server hostname does not
   resolve on the runner (renamed clusters need a new /etc/hosts entry;
   the installer's own probes fall back to the node IP, day-2 `oc` calls
   do not).

## Live recovery (already-running cycle)

If a cycle is mid-install with the ISO still attached and the node
boots it again on the post-install reboot (root cause 1 only, media
still attached and loop reads healthy):

1. Set the persistent `Continuous`/`Hdd` override + disk-first
   `BootOrder` via `set_persistent_boot_disk` /
   `set_boot_order_disk_first` (iDRAC is independent of node power).
2. The current cycle's next reboot then boots the installed disk; the
   node-side install continues (bootstrap-in-place) without intervention.
3. The runner's stale cluster id 404s are harmless for the node: the
   wait retries and re-syncs once the cluster API at `:6443` answers.

**Never eject while the node runs the live ISO** — see the fix section
above (loop1 EIO). If the media was already ejected and loop reads
fail, re-inserting does not restore the detached loop device; reboot
the node into the ISO with a fresh `cmd_deploy` cycle instead.

## Stale cluster id in the runner (defense in depth)

The 404 loop has a second, runner-side half: `openshift-install agent
wait-for install-complete` resolves the cluster id from the infra-env id
in `.openshift_install_state.json` (the state file holds **only** the
infra-env id — no cluster id), then caches the cluster id in memory for
the life of the process. After a node reboot wipes the assisted-service
DB, the cached id 404s forever (`Unable to retrieve cluster metadata ...
[404] v2GetClusterNotFound`, every ~2s, only while the agent API is up)
until the ~90m attempt expires — even though a fresh process would
re-resolve the current cluster by infra-env id.

`cmd_wait_install` therefore runs `wait-for` via
`_run_wait_for_install_complete`, a watchdog that counts
cluster-metadata 404s in `.openshift_install.log` (incrementally, from
the attempt's starting offset). At `INSTALL_WAIT_STALE_CLUSTER_404S`
(default 20) with the agent API reachable, it terminates the process
and restarts it — a fresh process re-resolves the cluster by infra-env.
This covers reboots the ISO eject cannot prevent (e.g. a manual reboot
during the install). `INSTALL_WAIT_STALE_CLUSTER_404S=0` disables it.

## Verification

- After the fix's reboot: `grep -o 'coreos.liveiso=[^ ]*' /proc/cmdline`
  must print **nothing** (`NO-LIVEISO (booted from disk)`).
- `VirtualMedia/CD` stays `Inserted: true` during install and reports
  `Inserted: false` only after install-complete.
- Tests: `TestBootDiskAfterISO` (API wait, no-eject, BootOrder reorder)
  and `TestPersistentBootDisk` in `test_idrac_sushy.py`.
