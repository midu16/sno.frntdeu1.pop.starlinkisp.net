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

New install step **`Eject ISO + pin boot to disk (after ISO boot)`**
(`cmd_set_boot_disk_after_iso`), between `deploy` and
`wait-for install-complete`:

1. Poll the agent API on the rendezvous IP
   (`http://<node>:8090/api/assisted-install/v2/infra-envs`) until it
   answers — that proves the one-time VirtualCD boot was consumed and
   the ISO is fully running. Fails loudly after `IDRAC_ISO_BOOT_WAIT_SEC`
   (default 900 s) instead of silently skipping the fix.
2. **Eject the virtual media** (`VirtualMedia/CD` → `eject_media()`).
   The live system runs entirely from RAM, so detaching the CD is safe;
   with no bootable CD, every later reboot (image write → bootstrap →
   installed system) falls through to `HardDisk.List` and boots the
   installed system.
3. Set the persistent `Continuous`/`Hdd` Redfish override as a second,
   independent guard (best effort — see root cause 2).

`cmd_deploy` clears the persistent override before applying its
one-time VirtualCD boot, so the ISO boot of the next run is unaffected.

## Live recovery (already-running cycle)

If a cycle is mid-install with the ISO still attached:

1. Eject while the node runs (the iDRAC is independent of node power):
   ```python
   import idrac_sushy as m
   _, manager, _ = m.connect("192.168.1.228", "root", "<idrac-pw>")
   cd = m.require_cd(manager)
   cd.eject_media()          # inserted: True -> False
   ```
2. The current cycle's next reboot then boots the installed disk; the
   node-side install continues (bootstrap-in-place) without intervention.
3. The runner's stale cluster id 404s are harmless for the node: the
   wait retries and re-syncs once the cluster API at `:6443` answers.

## Verification

- After the fix's reboot: `grep -o 'coreos.liveiso=[^ ]*' /proc/cmdline`
  must print **nothing** (`NO-LIVEISO (booted from disk)`).
- `VirtualMedia/CD` reports `Inserted: false` after the new step.
- Tests: `TestBootDiskAfterISO` (API wait, eject, no-eject-when-absent)
  and `TestPersistentBootDisk` in `test_idrac_sushy.py`.
