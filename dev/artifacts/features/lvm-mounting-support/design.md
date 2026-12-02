---
slug: lvm-mounting-support
issue: https://github.com/openrelik/openrelik/issues/40
created: 2026-12-02
by: hacktobeer (Ramses de Beer)
---
# Design: Add LVM2 mounting support

## Summary

`BlockDevice` learns to mount filesystems stored on LVM2 logical volumes. It reads the
LVM metadata from the image's own loop or NBD device without activating anything, then
creates a uniquely named, read-only device-mapper mapping for each supported logical
volume and mounts that mapping read-only. Nothing in the kernel carries the volume group
or logical volume name, so several workers can mount the same image at the same time
without sharing or colliding with LVM state. Linear and striped logical volumes are
supported. Other segment types are skipped with a warning.

## Background

Linux disk images often put their filesystems on LVM2 logical volumes. `BlockDevice`
currently mounts only filesystems it recognises directly on a partition or whole disk,
so an LVM image produces no mountpoints. The idea is in `idea.md` (#40).

The first implementation, on `code/lvm-mounting-support`, activates the volume group
with `vgchange -ay <vg>` and deactivates it with `vgchange -an <vg>`. That works for one
mount at a time on a quiet host, but it fails under the deployment this feature is for:
workers are privileged containers on one kernel, and each container maps the image to its
own loop or NBD device.

LVM activation is host-global. It creates `/dev/mapper/<vg>-<lv>` and
`/dev/<vg>/<lv>`, and a second container mounting the same image asks for the same names.
Two different images whose volume groups or logical volumes share a name collide in the
same namespace. `vgchange -an` from one container can deactivate a volume group another
container is still reading. The host's own volume groups are in the same namespace as
well. The research in `research-lvm.md` records the failure modes and the options.

Turbinia's prior art (`turbinia/workers/partitions.py:80`,
`turbinia/processors/mount_local.py:257`) identifies a logical volume by UUID with dfVFS,
then runs `lvdisplay --colon --select lv_uuid=<uuid>` and `vgchange -a y <vg>`. That
removes the guesswork about which logical volume to mount, but activation is still by
volume group name and there is no protection between concurrent tasks. It does not meet
the concurrency requirement here.

The design follows three decisions taken with the user:

- Each container maps the image to its own loop or NBD device. Duplicate PV UUIDs across
  containers are expected.
- The first version supports linear and striped logical volumes.
- A crashed worker may leave device-mapper and loop devices behind. Unique names make
  those leftovers harmless; removing them is operational work, not part of the mount.

## Proposal

Analysts see LVM filesystems in the same mount list as ordinary partition filesystems.
Workers that mount disk images (extraction, yara, analyzer-logs, containers) return the
contents of supported logical volumes without a configuration change. The worker images
gain the `lvm2` package, which also provides `dmsetup` on Debian and Ubuntu.

There is no user interface or API change. `BlockDevice.setup()` and `mount()` keep their
signatures and return the same list of mountpoints.

## Technical design

### Discovery and scoping

`setup()` keeps the existing path: map the image read-only with `losetup` or `qemu-nbd`,
read `lsblk` JSON, then probe the block device and its children with `blkid`. A device
whose type is `LVM2_member` is a physical volume. Collect every physical volume in the
image, whether it is the whole disk or one or more partitions, before asking LVM about any
volume group. A single volume group may span several partitions of one image, and reading
it once with all its physical volumes avoids duplicate mounts and misleading missing-PV
warnings.

The physical volume device path matters. `blkid` reports the path that LVM must be given:
`/dev/loop0` for a whole-disk physical volume, `/dev/loop0p1` for a partition. Passing the
enclosing disk instead of the partition excludes the physical volume from LVM's view.

### Metadata queries

Run the LVM reporting tools read-only with the image's own devices:

```bash
sudo pvs --noheadings --units b --nosuffix --reportformat json --nohints \
  --devices /dev/loop0p1,/dev/loop0p2 \
  -o pv_name,pv_uuid,vg_name,vg_uuid,pe_start,pv_size

sudo lvs --segments --noheadings --units b --nosuffix --reportformat json --nohints \
  --devices /dev/loop0p1,/dev/loop0p2 \
  -o lv_name,lv_uuid,vg_name,lv_size,vg_extent_size,segtype,seg_start,seg_size,\
seg_pe_ranges,stripe_size
```

`--devices` restricts LVM's view to the devices named. Another container's loop device
holding the same physical volume is not visible, so LVM's duplicate-PV handling does not
choose between them. Host volume groups are out of reach for the same reason. `--nohints`
keeps the command from updating a hints file. None of these commands activate a volume
group or write to the image.

`lvs` cannot report logical volume and physical volume fields in the same `seg` report, so
`pvs` supplies `pe_start` and `lvs` supplies the segments. Logical volumes are
deduplicated by `lv_uuid`; a volume group read through several physical volumes appears
more than once otherwise.

### Segment validation and table construction

All sizes are bytes because of `--units b --nosuffix`:

- `pvs.pe_start` is the offset from the start of the physical volume device to the first
  extent.
- `lvs.vg_extent_size` is the size of one physical extent.
- `lvs.seg_start` and `lvs.seg_size` are the offset and length of a segment inside the
  logical volume.
- `lvs.seg_pe_ranges` is `pv_device:first_pe-last_pe` for each area of the segment.
- `lvs.stripe_size` is the stripe chunk size for a striped segment.

A linear segment becomes one table line:

```text
<seg_start/512> <seg_size/512> linear <pv_device> <(pe_start + first_pe*extent_size)/512>
```

A striped segment with `n` areas becomes:

```text
<seg_start/512> <seg_size/512> striped <n> <stripe_size/512> \
  <pv1> <off1> <pv2> <off2> ...
```

The offset in the physical volume includes `pe_start`. Leaving it out reads the wrong
bytes. This was checked against the host's own volume group `nfsgroup`: `pvs` reports
`pe_start` 1048576 bytes, and the kernel table for `nfsgroup-nfsvolume` is
`0 488390656 linear 259:0 2048`. The 2048 sectors are exactly `pe_start/512`.

An LV is skipped with a warning rather than mounted when any of these checks fail:

- a segment type other than `linear` or `striped`;
- the first segment does not start at 0;
- segments are not contiguous or do not cover `lv_size`;
- the extent range length does not match `seg_size`;
- a source device is not one of the image's physical volumes, which happens with a
  partial acquisition or a volume group that spans disks.

Mounting a wrong extent silently is worse than returning no mountpoint.

### Device creation and mounting

Each mapping gets a fresh name, `openrelik-<instance_id>-<index>`, where `instance_id` is
a random hex string generated per `BlockDevice` instance. The name is created with:

```bash
sudo dmsetup create --readonly --addnodeoncreate <name> --table "<table lines>"
```

`--readonly` marks the device read-only at the device-mapper level.
`--addnodeoncreate` makes `/dev/mapper/<name>` appear even where udev does not run.
The mapping reads from the same loop or NBD device that LVM was queried through, so the
kernel needs no LVM object and no name derived from the image.

The mount path is unchanged: choose the read-only options from the filesystem type
(`ro,norecovery` for XFS, `ro,noload` for ext, otherwise `ro`) and mount
`/dev/mapper/<name>`. The created names are tracked on the instance.

A failed `dmsetup create` or mount removes the mappings created in that attempt and raises
`RuntimeError` with the command and its output. A physical volume with no supported
logical volume logs a warning and contributes no mount target; that is not an error.

### Cleanup and failure handling

`umount()` unmounts the filesystems, removes this instance's mappings in reverse creation
order with `dmsetup remove`, then detaches the loop or NBD device. Removing a mapping
retries once if the device is reported busy. There is no volume group to deactivate.

The failure path in `setup()` follows the same order before it detaches the block device,
unmounts EWF, and releases the Redis lock. If the container dies, its device-mapper and
loop devices can remain. Their names are unique to that instance and contain no volume
group or logical volume identity, so a later mount never selects, reuses, or deactivates
them. They consume device numbers until an operator or the host removes them.

### Concurrency

Two containers mounting the same image each have their own loop or NBD device with the
same PV and VG UUIDs. Each container runs its scoped `pvs`/`lvs`, builds the same extent
tables, and creates its own device-mapper names. The identical UUIDs never enter the
kernel naming, so neither container sees or affects the other.

Two different images with the same volume group and logical volume names are equally
independent. Host volume groups stay outside every query. A partial acquisition skips the
logical volumes whose extents are not present.

### Out of scope

Thin, thin-pool, cache, RAID, mirror, snapshot, and encrypted logical volumes are
detected and skipped with a warning. Supporting them needs either a device-mapper target
built from LVM's own metadata (thin) or writable metadata and normal LVM activation
(everything else); both are larger changes than this design.

### Spec impact

`spec.md` on main was written for the activation approach. R6 (activate and deactivate
volume groups), T2 (activation helpers), and T4 (deactivate in `umount()`) describe
behaviour this design removes. They need a revision in a separate spec PR after this
design is approved. The tasks currently ticked on main do not reflect this design.

## Alternatives considered

Name-based volume group activation is the current branch and the Turbinia approach. It is
simple and uses the LVM commands directly, but it creates host-global names, cannot mount
the same image twice, and lets one worker deactivate another worker's volume group. It
does not meet the requirement.

A host-scoped lock or a reference count keyed by volume group name or UUID would serialize
or share activation. Serializing means the second container waits for the first to finish,
which defeats concurrent mounting of the same image. A reference count still needs the
volume group name in the kernel, so different images with the same name collide. Both need
renewal, stale-record handling, and a reconciler.

A copy-on-write overlay plus `vgrename` or `vgimportclone` gives each worker its own
volume group name and, for `vgimportclone`, new PV and VG UUIDs, then activates the renamed
group normally. It supports every layout LVM can activate, including thin. It also adds a
device-mapper snapshot, a writable scratch file, metadata writes, and a longer cleanup
order. The image itself stays unchanged, but the worker now depends on writable overlay
state for a read-only task. This is the right base if broad layout support becomes a
requirement; it is more than the current scope needs.

Parsing LVM metadata in Python, as Dissect and the Sleuth Kit do, avoids the LVM tools and
the duplicate-PV question completely. It also means maintaining an on-disk format parser
or adding a large dependency, and a mapping still has to be created in the kernel to mount
it. Using the LVM report tools read-only keeps the change small; the userspace parser
remains an option if the scoped queries prove unreliable.

## Risks and open questions

The main unverified point is `--devices` and duplicate physical volumes. The LVM manuals
say devices not listed appear missing, and the scoped queries should never see another
container's loop, but this was not exercised with two loop devices over one image. A
privileged prototype with two loops and two concurrent mapping processes should confirm
there are no duplicate-PV warnings, that both mappings read the same bytes, and that
removal is clean. If `--devices` is not sufficient, the fallback is a per-instance
`LVM_SYSTEM_DIR` with a device filter limited to the image.

LVM report fields and JSON output vary between versions. The worker base is Ubuntu 24.04
with LVM 2.03.x. The implementation should parse the JSON, tolerate the `B` suffix or use
`--nosuffix` where supported, and fail clearly on a missing field. The reports used here
were checked against LVM 2.03.31 on the development host.

Striped table construction depends on the order of devices and the units of `stripe_size`
as reported by `lvs`. A synthetic striped LV should confirm both before that path is
enabled. If the report is ambiguous, ship linear only and skip striped with a warning
until the mapping is tested.

`dmsetup` names have a length limit, `/dev/mapper` must be reachable from the privileged
container, and `dmsetup remove` can fail while a process still holds the device. The names
here are short, and the existing worker deployments already map `/dev`, but the container
images need the `lvm2` package so `dmsetup` is present.

Leftover mappings from a killed worker are accepted as operational residue. They can
exhaust device numbers if crashes are frequent. A startup reconciler that removes
`openrelik-*` mappings whose backing loop is gone could be added later; it is not part of
this design.
