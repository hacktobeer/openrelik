---
slug: lvm-mounting-support
issue: https://github.com/openrelik/openrelik/issues/40
created: 2026-11-10
by: hacktobeer (Ramses de Beer)
---
# Review Round 1

Date: 2026-11-10
Checks run:
- `uv run pytest tests/test_mount_utils.py -k "IsLvm2Member or RequiredLvmToolsAvailable or GetVgName or ActivateVolumeGroup or GetLogicalVolumes or DeactivateVolumeGroups or GetLvmMountTargets or GetFsTypeNoFilesystem or GetFsTypeMissingDeviceIsNotNoFilesystemError or ParsePartitionsSkipsLvmProbeForSmallPartitions"` — 18 passed.
- LVM integration tests not run: host lacks root password-less sudo, loop/NBD setup, and the `blkid`/`fdisk`/`pvs`/`lvs`/`vgchange` tools.

What this change does: it teaches `BlockDevice` to find LVM2 physical volumes (PVs) on whole disks and on partitions. It activates the volume group (VG) with `vgchange`, mounts the logical volumes (LVs) read-only, and deactivates the VG on cleanup. It also adds `NoFilesystemError` to tell "device has no filesystem" apart from other `blkid` failures.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done (umount half); the "failed `setup()` deactivates VGs" half is untested — see finding 4.
- R7: missing: no worker Dockerfile installs `lvm2`.
- R8: done

## Must fix

1. **Dockerfiles do not install `lvm2`** (`workers/yara/Dockerfile`, `workers/containers/Dockerfile`, `workers/extraction/Dockerfile`, `workers/analyzer-logs/Dockerfile`)
   - **What this is:** Spec T5/R7 says add `lvm2` to these four worker images. None of them do; the diff touches only `mount_utils.py` and its test.
   - **Problem:** In production every LVM image fails: `_required_lvm_tools_available()` raises "Missing required LVM tools". The tests pass only because the dev host has `lvm2`. The feature is dead in the shipped workers.
   - **Fix:** add `lvm2` to the `apt-get install` list in all four Dockerfiles.
   - **If we skip it:** LVM images can never be mounted in production; R7 fails.

2. **VG name collisions across concurrent workers** (`mount_utils.py:634-657`, `661-683`, `752-777`)
   - **What this is:** VGs are activated and deactivated by name (`vgchange -ay/-an <name>`), and `volume_groups` is only a per-instance list of names.
   - **Problem:** VG names are host-global, not per-image. Two workers mounting two different images that both contain a VG named `openrelik-vg` (the test image's name; a common default) collide. `lvs openrelik-vg` can list the other worker's LVs (wrong evidence mounted), and one worker's `vgchange -an openrelik-vg` can deactivate the other's still-active VG. yara runs with `--concurrency=4`, so this overlap is expected, not rare.
   - **Fix:** activate/deactivate by VG UUID (`pvs -o vg_uuid`, then `vgchange --select vg_uuid=<uuid>`), or serialize LVM activation with a host-scoped lock.
   - **If we skip it:** possible wrong evidence mounted or broken/leaked mounts under normal concurrent load.

## Should fix

3. **Duplicate LVs for a VG spanning two PV partitions** (`mount_utils.py:511-517`)
   - **What this is:** each partition that is an LVM PV calls `_get_lvm_mount_targets`, which returns the full LV list for its VG.
   - **Problem:** an image with one VG on two partitions (e.g. `loop0p1` and `loop0p2`) appends the same LVs twice, so `partitions` becomes `[lv1, lv2, lv1, lv2]` and each LV is mounted twice.
   - **Fix:** skip `_get_lvm_mount_targets` when that VG is already active, or dedupe `partitions`.
   - **If we skip it:** duplicated mounts and double work on multi-PV images.

4. **No test for `setup()` failure after VG activation** (`libs/worker-common/tests/test_mount_utils.py`)
   - **What this is:** R6 says a failed `setup()` must deactivate activated VGs; the code does this (`mount_utils.py:158-163`), but no test drives a failure after activation.
   - **Problem:** the cleanup path can break silently. The EWF setup-cleanup tests never activate a VG, so this half of R6 is untested.
   - **Fix:** add a test where `_get_lvm_mount_targets` activates a VG and a later step raises, then assert `_deactivate_volume_groups` ran.
   - **If we skip it:** a regression in setup cleanup would not be caught.

## Nice to have

5. **blkid runs twice per partition** (`mount_utils.py:511-517`)
   - **What this is:** for a non-LVM partition, `_is_lvm2_member` runs `blkid`, then `_is_important_partition` runs it again.
   - **Problem:** doubles a `sudo blkid` subprocess per partition; small per call but adds up on images with many partitions.
   - **Fix:** probe the fstype once and reuse it for both checks (keep raising `NoFilesystemError` for no-fs partitions).
   - **If we skip it:** minor slowdown only.

Verdict: fix 1 and 2 first.

---

# Review Round 2

Date: 2026-12-02
Checks run:
- `uv run pytest -q` in `libs/worker-common`: 142 passed, 5 failed. The five failures are pre-existing on unmodified main: `test_BlkInfo`, `test_LoSetup`, `test_NbdSetup`, `test_ParsePartitions`, `test_MountWithNamedPartition` hard-code `/dev/loop0`, which this host's snapd holds. The LVM tests pass, including the sudo integration tests, the striped test, and the concurrent mount test. No loop or `openrelik-*` device-mapper devices were left behind.
- The four worker images were not built. `lvm2` depends on `dmsetup` in the Debian/Ubuntu package metadata.

What this change does: `BlockDevice` reads LVM metadata with scoped, read-only `pvs` and `lvs` calls and maps each supported linear or striped logical volume to a uniquely named, read-only device-mapper device, which `mount()` then mounts with the existing read-only options. It also adds `NoFilesystemError` so an existing device without a filesystem can be skipped, and installs `lvm2` in the four worker images that mount disk images.

## Requirements
- R1: done
- R2: done
- R3: done; the unformatted-LV skip is tested, the "remaining supported logical volumes are still mounted" clause is not
- R4: implemented, but the two tests the spec names for it do not exist
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done; the test checks distinct device-mapper names and that a file exists in both mounts, not that the contents match
- R10: done
- R11: done

## Must fix

1. **R4's exit-code-2 split has no test** (`libs/worker-common/openrelik_worker_common/mount_utils.py:686-691`, `dev/artifacts/features/lvm-mounting-support/spec.md:93-94`)
   - **What this is:** `_get_fstype()` raises `NoFilesystemError` only when `blkid` exits 2 and `os.path.exists(devname)` is true; a missing device still raises plain `RuntimeError`. The spec says `test_GetFsTypeNoFilesystem` and `test_GetFsTypeMissingDeviceIsNotNoFilesystemError` cover this. Neither method exists in `test_mount_utils.py`, and T1/T6 are ticked.
   - **Problem:** The branch that separates "unformatted device" from "device gone" is untested. If the `os.path.exists` guard is dropped or inverted, a missing device-mapper node becomes a `NoFilesystemError`; `_get_lvm_mount_targets()` then removes the mapping and continues, so setup succeeds with a logical volume silently missing instead of raising.
   - **Fix:** Add the two named tests: mock `subprocess.run` to return 2, patch `os.path.exists` true and assert `NoFilesystemError`, then false and assert a plain `RuntimeError`.
   - **If we skip it:** The spec claims coverage that does not exist, and an R4 regression passes CI.

## Should fix

2. **Nothing tests that remaining logical volumes still mount after a skipped one** (`libs/worker-common/tests/test_mount_utils.py:204-215`, `:1002-1023`)
   - **What this is:** R3 requires that an unformatted LV is skipped and the remaining supported LVs are still mounted. Both tests named for R3 use data with a single LV, an unformatted one.
   - **Problem:** Change the `except NoFilesystemError` branch in `_get_lvm_mount_targets()` (`mount_utils.py:1098-1101`) to `return` or `break` instead of continuing, and both tests still pass while a mixed LVM image mounts nothing.
   - **Fix:** Give `test_GetLvmMountTargetsIgnoresUnformattedLogicalVolume` two grouped LVs where the first raises `NoFilesystemError` and the second is supported, then assert the second target is returned.
   - **If we skip it:** R3's second clause can regress without a failing test.

3. **The spec says the mount tests assert read-only and identical contents, but they only check file presence** (`libs/worker-common/tests/test_mount_utils.py:216-301`, `dev/artifacts/features/lvm-mounting-support/spec.md:96-106`)
   - **What this is:** The spec states that the integration tests assert the files are readable read-only and that the concurrent test asserts identical contents. Every assertion is `assertFileExists(...)`; none opens a file for write, and the concurrent test never compares the two files.
   - **Problem:** If the `ro,noload` / `ro,norecovery` options were dropped from `mount()`, or the two concurrent mounts returned different data, the LVM tests would still pass. `test_CreateDmDevice` does check the `--readonly` flag on `dmsetup create`, so only the mount-level behavior is uncovered.
   - **Fix:** In the integration tests, assert that `open(path, "w")` on a file under the mountpoint raises, and in `test_ConcurrentMountSameImage` compare `read_bytes()` of `testfile.txt` from both mountpoints.
   - **If we skip it:** The spec overstates the tests, and a read-only mount regression goes unnoticed.

Verdict: fix 1 first.

Not checked: the four worker images were not built.

---

# Review Round 3

Date: 2026-12-02
Checks run:
- `uv run pytest -q` in `libs/worker-common`: 144 passed, 5 failed. The five failures are exactly the known `/dev/loop0` environment cases (`test_BlkInfo`, `test_LoSetup`, `test_NbdSetup`, `test_ParsePartitions`, `test_MountWithNamedPartition`). All LVM mapping, concurrency, read-only and cleanup tests pass.

What this change does: `BlockDevice` detects LVM2 physical volumes on a whole disk or on partitions, reads the volume group metadata with device-scoped `pvs`/`lvs` calls, and builds a read-only device-mapper device for each supported linear or striped logical volume. It mounts those mappings read-only and removes them in `umount()` and in the `setup()` failure path. It also adds `lvm2` to the four worker images that mount disk images, plus unit and integration tests and synthetic test images.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done
- R11: done

## Round 2 fixes
1. Verified. `test_GetFsTypeNoFilesystem` covers exit 2 on an existing device (`NoFilesystemError`), and `test_GetFsTypeMissingDeviceIsNotNoFilesystemError` covers exit 2 on a missing device (plain `RuntimeError`). Both pass.
2. Verified. `test_GetLvmMountTargetsIgnoresUnformattedLogicalVolume` now supplies two logical volumes (`lv-uuid-1` unformatted, `lv-uuid-2` supported), asserts the supported one is returned, and asserts only the unformatted mapping is removed.
3. Verified. `assertFileIsReadOnly` checks `statvfs` `ST_RDONLY` and that a write raises `OSError`, and it is used by every LVM mount test. `test_ConcurrentMountSameImage` reads the file from both mounts and asserts the bytes are equal.

## Should fix

1. **The spec names a test that does not exist** (`libs/worker-common/openrelik_worker_common/mount_utils.py:614-619`, `dev/artifacts/features/lvm-mounting-support/spec.md:117`)
   - **What this is:** `_get_lvm_devices` skips a partition smaller than `min_partition_size` before probing it for an LVM signature.
   - **Problem:** The spec lists `test_ParsePartitionsSkipsLvmProbeForSmallPartitions` as coverage for this, but no such test exists. `test_GetLvmDevicesPartitions` uses `min_partition_size=1`, so its 1024-byte children are both probed and the skip branch is never exercised. If the comparison changes, a small partition carrying an LVM signature is passed to `pvs`/`lvs` and its logical volumes are mapped even though the minimum size says to ignore it, and the suite stays green.
   - **Fix:** Add the named test with `_is_lvm2_member` mocked: give `_get_lvm_devices` one child below and one at or above `min_partition_size`, and assert only the larger child is probed and returned. If the skip is meant to stay untested, remove the test name from the spec instead.
   - **If we skip it:** The size filter has no regression guard and the spec and tests disagree.

Verdict: fix 1 first.

Not checked: the four workers' unit suites, since only their Dockerfiles changed there.

---

# Review Round 4

Date: 2026-12-03
Checks run:
- `uv run pytest -q` in `libs/worker-common`: 145 passed, 5 failed. The five are the known `/dev/loop0` environment cases, identical on unmodified main.
- The LVM integration tests ran against real loop and device-mapper devices and passed: `test_MountLVMWholeDiskExt4`, `test_MountLVMWholeDiskQcow2`, `test_MountLVMPartitionExt4`, `test_MountLVMStripedExt4`, `test_MountLVM2MemberUnformattedLV`, and `test_ConcurrentMountSameImage`.
- The parser was compared against real `pvs`/`lvs` JSON from the linear and striped images (`pvs` uses `"pv"`, `lvs --segments` uses `"seg"`, striped `seg_pe_ranges` is space separated, `stripe_size` is `0` for linear).
- Every `BlockDevice` caller in `workers/analyzer-logs`, `workers/yara`, `workers/extraction` and `workers/containers` calls `umount()` in a `finally`. `lvm2` is in the final image stage of all four Dockerfiles.

What this change does: `BlockDevice` detects LVM2 physical volumes on a whole disk or on partitions, reads the volume group metadata with read-only `pvs`/`lvs` scoped to the image's own loop or NBD devices, and creates a read-only, per-instance device-mapper mapping for each linear or striped logical volume, which it mounts read-only. Unformatted logical volumes and layouts it cannot map safely are skipped with a warning. The worker images that mount disk images install `lvm2`.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done
- R11: done

## Round 3 fix
- Verified. `test_ParsePartitionsSkipsLvmProbeForSmallPartitions` gives `_get_lvm_devices` a 1 MB child and a child exactly at `min_partition_size`, asserts the small child is not probed, and passes. `test_GetLvmDevicesPartitions` covers the returned half.

Verdict: LGTM

Not checked: the four worker images were not built, so `lvm2` and `dmsetup` inside them are reviewed, not exercised.
