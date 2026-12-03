---
slug: lvm-mounting-support
issue: https://github.com/openrelik/openrelik/issues/40
created: 2026-11-10
by: hacktobeer (Ramses de Beer)
---
# Spec: Add LVM2 mounting support

Implements idea.md (#40), following design.md.

## Scope

- Detect LVM2 physical volumes on a whole disk and on partitions in `BlockDevice`.
- Read LVM metadata read-only with `pvs` and `lvs`, scoped to the image's own loop or
  NBD devices.
- Map linear and striped logical volumes to per-instance, read-only device-mapper
  devices with unique names, and mount those mappings read-only.
- Skip logical volumes without a filesystem signature, and logical volumes whose
  segment layout cannot be mapped safely.
- Distinguish "no filesystem on an existing device" from other `blkid` failures.
- Install the `lvm2` package in the worker images that mount disk images.
- Out of scope: volume group activation, thin, thin-pool, cache, RAID, mirror,
  snapshot and encrypted logical volumes, userspace LVM metadata parsing, and
  copy-on-write overlays.

## Requirements

- R1: A whole-disk LVM2 physical volume (raw or QCOW2) is detected, its supported
  logical volumes are mapped and mounted read-only.
- R2: An LVM2 physical volume on a partition is detected, its supported logical
  volumes are mapped and mounted read-only.
- R3: A logical volume without a filesystem signature is skipped with a warning; the
  remaining supported logical volumes are still mounted.
- R4: `blkid` returning exit code 2 for an existing device raises
  `NoFilesystemError`, while exit code 2 for a missing device raises a plain
  `RuntimeError`.
- R5: Logical volumes are mounted with the same read-only options as the existing
  mount path, and the source image is not written to. No volume group is activated
  and no LVM metadata is written.
- R6: Each supported logical volume becomes a read-only device-mapper device named
  `openrelik-<instance_id>-<index>`, built from scoped read-only metadata. The name
  contains no volume group or logical volume identity.
- R7: Worker images that mount disk images install `lvm2`, so `pvs`, `lvs` and
  `dmsetup` are available.
- R8: Failures from `pvs`, `lvs` and `dmsetup` propagate as `RuntimeError` with the
  failing command and its output.
- R9: Two `BlockDevice` instances mounting the same image at the same time create
  separate device-mapper devices and both read the same logical volume contents.
- R10: `umount()` removes this instance's device-mapper devices before detaching the
  block device. A failed `setup()` unwinds partial mappings, the block device, the
  EWF mount, and the Redis lock.
- R11: A logical volume is skipped with a warning, not mounted, when its segment
  type is not `linear` or `striped`, when a segment lies on a physical volume that
  is not part of the image, or when the segment metadata is non-contiguous or does
  not match the LV size.

## Tasks

- [x] T1: Add `NoFilesystemError` and change `_get_fstype()` to raise it only when
  `blkid` exits 2 for an existing device, in
  `libs/worker-common/openrelik_worker_common/mount_utils.py` (R4).
- [x] T2: Add the LVM helpers `_is_lvm2_member`, `_required_lvm_tools_available`,
  `_get_lvm_devices`, `_lvm_report` (`pvs`/`lvs` JSON with `--devices`, `--nohints`,
  `--units b`, `--nosuffix`), `_build_lvm_table`, `_get_lvm_mount_targets`,
  `_wait_for_dm_device`, and `_get_dm_fstype` in `mount_utils.py` (R1, R2, R3, R6,
  R8, R11).
- [x] T3: Wire LVM detection into `_parse_partitions()` for the whole-disk and
  per-partition cases, collect all physical volumes in the image, and deduplicate
  logical volumes by `lv_uuid` (R1, R2, R3, R11).
- [x] T4: Create the per-instance read-only device-mapper devices with
  `dmsetup create --readonly --addnodeoncreate`, track them, and remove them in
  `umount()` and in `setup()`'s failure path (R5, R6, R10).
- [x] T5: Add `lvm2` to the worker Dockerfiles that mount disk images:
  `workers/analyzer-logs/Dockerfile`, `workers/containers/Dockerfile`,
  `workers/extraction/Dockerfile`, `workers/yara/Dockerfile` (R7).
- [x] T6: Add unit tests for the `pvs`/`lvs` report parsing, table construction,
  unsupported segment types, missing physical volumes, and non-contiguous segments,
  with mocked JSON reports (R4, R8, R11).
- [x] T7: Add integration tests and synthetic LVM test images for whole-disk,
  partition, striped, QCOW2, unformatted logical volumes, concurrent mounts of one
  image, and cleanup, in `libs/worker-common/tests/test_mount_utils.py` and
  `libs/worker-common/test_data/` (R1, R2, R3, R6, R9, R10).

## Tests

- R1: `test_MountLVMWholeDiskExt4` and `test_MountLVMWholeDiskQcow2` map a whole-disk
  LVM image and assert the logical volume's files are reachable.
- R2: `test_MountLVMPartitionExt4` maps a partition PV and asserts the logical
  volume's files are reachable. `test_MountLVMStripedExt4` does the same for a
  striped LV over two partition PVs.
- R3: `test_MountLVM2MemberUnformattedLV` and
  `test_GetLvmMountTargetsIgnoresUnformattedLogicalVolume` assert an unformatted LV is
  skipped without error.
- R4: `test_GetFsTypeNoFilesystem` and
  `test_GetFsTypeMissingDeviceIsNotNoFilesystemError` cover the exit-code-2
  distinction.
- R5 and R6: `test_BuildLvmTableLinear`, `test_BuildLvmTableStriped`, and
  `test_BuildLvmTableMultiSegment` assert the generated tables include `pe_start` and
  the correct per-instance names. `test_CreateDmDevice` asserts the read-only
  `dmsetup` command, and the integration mount tests assert the files are readable
  read-only. `test_WaitForDmDevice*` and `test_GetDmFstype*` cover waiting for a new
  device-mapper device to become readable and retrying `blkid` under concurrent
  mounts.
- R8: `test_LvmReportError`, `test_LvmReportInvalidJson`, `test_CreateDmDeviceError`,
  `test_RemoveDmDevicesError`, and
  `test_GetLvmMountTargetsPropagatesUnexpectedErrors` assert error propagation.
- R9: `test_ConcurrentMountSameImage` starts two `BlockDevice` instances on one image
  with separate loop devices and asserts distinct device-mapper names and identical
  readable contents.
- R10: `test_RemoveDmDevices`, `test_SetupFailureRemovesDmDevices`, and the
  integration tests' `umount()` assertions cover mapping cleanup before the block
  device is detached.
- R11: `test_BuildLvmTableSkipsUnsupportedSegtype`, `test_BuildLvmTableSkipsMissingPv`,
  `test_BuildLvmTableSkipsNonContiguous`, `test_BuildLvmTableSkipsExtentMismatch`, and
  `test_BuildLvmTableSkipsShortCoverage` assert unsupported layouts produce no mount
  target and a warning.
- `test_IsLvm2Member`, `test_RequiredLvmToolsAvailable_*`, `test_LvmReport`,
  `test_ParsePeRanges`, `test_NewDmName`, `test_GetLvmDevicesWholeDisk`,
  `test_GetLvmDevicesPartitions`, and
  `test_ParsePartitionsSkipsLvmProbeForSmallPartitions` cover the helpers.

## Rollout

Worker images that mount disk images are rebuilt with the `lvm2` package; no
database migration or server configuration change. The `BlockDevice` docstring notes
the `lvm2` requirement for the container.

This spec is implemented on `code/lvm-mounting-support`. The activation helpers from
the earlier draft are replaced by the mapping path above.
