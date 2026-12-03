---
slug: lvm-mounting-support
issue: https://github.com/openrelik/openrelik/issues/40
created: 2026-11-10
by: hacktobeer (Ramses de Beer)
---
# Research: LVM activation and concurrency

Notes on what goes wrong when several OpenRelik workers mount disk images that
contain LVM2 volume groups, and on every approach examined so far. Research only:
the options are recorded with their caveats and not ranked.

Code references are against `code/lvm-mounting-support` in
`libs/worker-common/openrelik_worker_common/mount_utils.py`. Line numbers are from
that branch at the time of writing.

## Use case

An analyst submits a Linux disk image to a worker that mounts filesystems
(extraction, yara, analyzer-logs, containers). The image may be raw, QCOW2 or EWF,
and its filesystems may live on LVM2 logical volumes rather than on plain
partitions. `BlockDevice` maps the image read-only to a loop or NBD device, parses
`lsblk`, and mounts what it finds.

LVM adds a layer: a physical volume (PV) belongs to a volume group (VG), and the VG
is divided into logical volumes (LV) that hold the filesystems. Reaching the
filesystems means making kernel device-mapper devices for the LVs.

The current branch does this by activating the VG with `vgchange -ay <name>`
(`mount_utils.py:661`), listing the LVs with `lvs` (`mount_utils.py:689`), and
mounting each LV read-only. It deactivates the VGs in `umount()`
(`mount_utils.py:752`, `mount_utils.py:935`).

Two properties of the deployment make this fragile:

- Every worker container is privileged and shares the host kernel. Device-mapper
  devices are kernel-global objects, not container-local.
- Most workers run one Celery task at a time, but several workers run on the same
  node. `workers/yara/Dockerfile` runs `--concurrency=4`. All other worker
  Dockerfiles in the repository run `--concurrency=1`, but they still share the
  host with each other and with yara.

A single workflow can also mount the same image more than once: extraction and yara
on the same evidence are separate tasks with separate `BlockDevice` instances.

## Challenges

### C1. LVM identity lives in the image, not in the mount

The PV UUID and VG UUID are stored in LVM metadata on the image. Two loop devices
over the same file therefore report the same PV UUID and the same VG UUID. A UUID
identifies an image; it does not identify a mount of that image.

Consequence: keying any concurrency control on the UUID alone distinguishes
different images, and cannot distinguish two mounts of one image.

### C2. Device-mapper names are global and name-derived

`vgchange -ay` creates a device-mapper device named `<vgname>-<lvname>`, with a
hyphen inside either name escaped as two hyphens, and a symlink
`/dev/<vgname>/<lvname>`. Source: Red Hat LVM administration guide, `dmsetup`
chapter — "An LVM device is expressed as the volume group name and the logical
volume name separated by a hyphen. A hyphen in the original name is translated to
two hyphens."

Two different images that both contain VG `ubuntu` and LV `root` both want the name
`ubuntu-root`. Device-mapper names must be unique in the kernel, so the second
activation cannot proceed.

### C3. LVM offers no option to choose the device-mapper name

`lvm.conf(5)` (LVM 2.03.31) has two name-related settings, and neither changes the
name the kernel creates:

- `devices/preferred_names` — "Select which path name to display for a block
  device." Display only.
- `devices/filter` — which devices are scanned.

No `activation/` setting for a name prefix or suffix was found. The name follows
from the VG name.

### C4. Duplicate PVs when one image is visible twice

When two devices present the same PV UUID, LVM picks one and ignores the other:

> `Found duplicate PV bUO24Zb2mJGJrTSTRs87Lwrumlu72A1T: using /dev/loop2 not /dev/loop1`

The LVM FAQ uses two loop devices as its worked example. If resolution is
ambiguous, activation may be refused outright: "Cannot activate LVs in VG while PVs
appear on duplicate devices". `devices/allow_changes_with_duplicate_pvs` defaults to
0, which blocks changes while duplicates are present; setting it to 1 is the
documented workaround for multipath, and it changes host-wide configuration.

### C5. Duplicate VG names change command behaviour

Two VGs with the same name but different UUIDs cause LVM to pick one and warn:

> `WARNING: Duplicate VG name export: Existing fjM9qy-... (created here) takes precedence over SB3NfW-...`

Query results then describe whichever VG won. Addressing the VG by UUID does not
always help: in the same thread, `vgchange -an <uuid>` failed with
`Volume group "SB3NfW-..." not found` because the other VG of the same name took
precedence.

### C6. A read-only image cannot be renamed

`vgrename` and `vgimportclone` both write LVM metadata. On a read-only loop device
they fail. Making a rename possible requires a writable path that is not the
evidence, i.e. an overlay.

### C7. Activation state must be unwound before detaching

An active LV holds the underlying loop or NBD device open through its
device-mapper table, so `losetup --detach` fails with "device is busy" until
`vgchange -an` has run. The branch already orders `_umount_all()` →
`_deactivate_volume_groups()` → `_detach_device()` for this reason
(`mount_utils.py:935`).

### C8. The host's own LVM is in the same namespace

A worker node that boots from LVM has its own VGs active in the same kernel. An
image containing a VG with the same name as the host's root VG collides with the
host, and the collision is with infrastructure rather than with another task.

### C9. Loop device numbers are recycled

`losetup --find` allocates from a small, host-wide pool and numbers are reused after
detach. Any persisted reference to `/dev/loopN` can point at different content
later. This is standard kernel behaviour; it was not verified against a specific
source for this document.

### C10. Host scoping depends on `NODENAME`

`_get_hostname()` (`mount_utils.py:219`) reads `NODENAME` and falls back to
`socket.gethostname()`. Inside a container the fallback is the container ID, which
differs per container. Today this only affects NBD device locking; any host-scoped
concurrency control depends on `NODENAME` being set correctly.

### C11. Partial acquisitions and multi-PV volume groups

A VG can span several PVs, which may be several partitions of one image or several
disks. An acquisition that captured only one disk yields a VG with missing PVs.
`vgchange` refuses to activate such a VG unless `--activationmode partial` or
`--activationmode degraded` is given. An LV whose extents lie partly on a missing
PV cannot be read completely.

## Options examined

Each option lists what it changes, what it addresses, and its caveats. Several are
primitives that combine; that is noted where relevant.

### O1. Name-based activation as implemented today

`vgchange -ay <name>`, `lvs <name>`, `vgchange -an <name>`
(`mount_utils.py:661`, `mount_utils.py:689`, `mount_utils.py:752`).

**Addresses:** nothing in C1–C5; works when one image is processed at a time and no
host VG has the same name.

**Caveats:**
- Two images with the same VG name collide on the device-mapper name (C2).
- Two mounts of one image hit duplicate-PV handling (C4).
- `vgchange -an <name>` from one task can deactivate a VG another task is using.
- No protection against the host's own VGs (C8).

### O2. `--devices` scoping on every LVM command

`pvs`, `lvs` and `vgchange` accept `--devices`, documented as: "Restricts the devices
that are visible and accessible to the command. Devices not listed will appear to be
missing. This option can be repeated, or accepts a comma separated list of
devices."

**Addresses:** C5 and C8 for queries. LVM cannot see the host's VGs or another task's
device, so "takes precedence" behaviour cannot select the wrong VG, and host LVs are
out of reach.

**Caveats:**
- Excluded devices "appear to be missing", not invisible. LVM still holds metadata
  referencing them, so warnings appear and `vgchange -ay` refuses when an LV has
  extents on an excluded PV (C11).
- The value must be the PV device, not the enclosing disk. If the PV is
  `/dev/loop0p1`, `--devices /dev/loop0` excludes the PV itself. A VG over two
  partitions needs both listed. Which device is the PV is only known after scanning,
  so the discovery call is the least isolated one.
- It was not verified whether LVM enumerates partitions of a device named in
  `--devices`. This needs a test.
- It scopes visibility, not shared mutable state. The hints file, the older
  `/etc/lvm/cache`, the `system.devices` devices file and the lock files under
  `/run/lock/lvm` remain host-global.
- All LVM commands still serialize on the global lock; `--nolocking` is documented
  as unsafe ("concurrent commands may produce incorrect results").

### O3. UUID addressing instead of name addressing

Replace positional VG names with `-S|--select vg_uuid=<uuid>` on `vgchange`/`lvs`
(`vgchange(8)` lists `-S|--select` and accepts "VG|Tag|Select" positionals).

**Addresses:** query and teardown targeting for different images that share a VG
name. A deactivation selects its own VG by identity rather than by name.

**Caveats:**
- Does not distinguish two mounts of the same image, because the UUID is identical
  (C1).
- Does not prevent the device-mapper name collision, so it does not make two
  same-named VGs activatable at once (C2).
- UUID addressing is not reliable while a same-named VG is present; the observed
  failure is `Volume group "<uuid>" not found` after a precedence warning (C5).

### O4. Host-scoped name lease, serialize activation

A Redis lease keyed on `hostname` and the VG name, held for as long as the VG is
active, so only one task at a time may claim that name on a host.

**Addresses:** C2 and C5 by exclusion rather than by disambiguation.

**Caveats:**
- Not a short lock. It must be held from `vgchange -ay` to `vgchange -an`, because
  the device-mapper name is claimed for the lifetime of the mount.
- A crashed holder blocks the name for the whole TTL. The existing
  `LOCK_TIMEOUT_SECONDS` is six hours (`mount_utils.py:70`). Renewal plus a
  reconciler that clears a lease whose loop device is gone or whose VG is inactive
  is required.
- Serialization, not parallelism: a second image with the same VG name cannot be
  mounted until the first finishes. For a long extraction this is a long wait.
- Fails fast instead of waiting avoids the wait but produces `device-mapper: create
  ioctl ... Device or resource busy` unless a pre-check raises a readable error. A
  pre-check has a check-then-act race; the losing side of the race still hits the
  device-busy error.
- Provides a better error, not correctness: mounting by path is still ambiguous
  (see O10's identity check).

### O5. Reference-counted sharing keyed on hostname + PV UUID + VG UUID

A Redis record per `hostname:vg:<vg_uuid>:pvuuid` with a holder count. The first
task activates and stores the loop device and LV paths; later tasks on the same image
reuse them; the last holder deactivates and detaches.

**Addresses:** C1 and C4 for the same-image case. Two tasks on one image share a
single activation instead of fighting over it. Avoids all metadata writes (C6).

**Caveats:**
- Different images with the same VG name get different keys, so both attempt
  activation and collide (C2/C5). A separate name-based exclusion is still needed.
- The activator's loop device is pinned by the device-mapper table, so the last
  holder must detach the activator's loop; the first task to finish cannot clean up
  after itself. The record must therefore carry the owner's loop device path.
- A stale record can name a loop device that has since been recycled (C9). Before
  detaching a recorded device, re-verify with `losetup -j` and the PV UUID.
- A non-owner's own loop device is unused by device-mapper, so it can be detached
  immediately; leaving it attached doubles the exposure to C4.
- The counter must be decremented exactly once on success, on setup failure after
  activation, on mount failure, on umount failure, and on process death. `setup()`
  already has four nested cleanup blocks (`mount_utils.py:114`); a leaked counter
  means the VG is never deactivated and the loop is never detached, so the host
  slowly exhausts `/dev/loop*`.
- Celery retries after a crash register a second holder for the same image. A bare
  `INCR`/`DECR` pair does not age out. A holder set with per-holder timestamps and
  expiry pruning recovers better.
- Host scoping depends on `NODENAME` (C10).
- `redis_client` is currently created only on the QCOW2/NBD path
  (`mount_utils.py:145`); the raw and EWF paths have `redis_client = None`, so the
  client would have to be created on every path.
- Sharing the same image shares the failure: the non-owner's mounts depend on the
  owner's loop device staying attached.
- Tests can only approximate concurrency: `fakeredis` does not reproduce TTL expiry
  mid-mount or contention between processes.

### O6. Copy-on-write overlay plus `vgrename`

Create a device-mapper snapshot over the read-only loop device with a writable
scratch file, then `vgrename <vg_uuid> openrelik_task_<id>` and activate the renamed
VG.

**Addresses:** C2 and C6. Unique VG names give unique device-mapper names, so two
images with the same original name can be active at once.

**Caveats:**
- Adds three pieces of kernel state per task: a `dmsetup` snapshot target, a loop
  device over the scratch file, and the scratch file itself. Each must be removed on
  every success and failure path, in the right order.
- `vgrename` changes only the VG name, not the PV UUID. Two loop devices over the
  same image still present the same PV UUID, so duplicate-PV handling (C4) still
  applies.
- `vgrename` requires the VG to be inactive; community guidance and mailing-list
  reports both note that renaming a VG with active LVs fails.
- The scratch file must be sized for metadata updates; the design notes collected so
  far suggest around 100 MB, which was not measured here.
- An incomplete design: it does not rescan LVM after the overlay appears, does not
  isolate LVM from the host's VGs, and the sample table uses a persistent snapshot
  flag where a throwaway overlay would not need it.
- Adds a dependency on `dmsetup` and on `/dev/mapper` reachability from the
  container.

### O7. Copy-on-write overlay plus `vgimportclone`

The same overlay, but using `vgimportclone` instead of `vgrename`. The manual:
"A duplicated VG cannot used until it is made to coexist with the original VG.
`vgimportclone` renames the VG associated with the specified PVs and changes the
associated VG and PV UUIDs." It takes `--basevgname` and appends a numeric suffix
when the name is taken.

**Addresses:** C2, C4 and C6. Name and both UUIDs become unique, which is the
condition the manual gives for coexistence.

**Caveats:**
- All the overlay caveats of O6: extra kernel state, cleanup ordering, scratch file,
  `dmsetup` dependency.
- `vgimportclone` is designed for hardware snapshots and cloned disks. Using it on a
  forensic image presented through a CoW overlay is the intended use, but it was not
  exercised here.
- Still writes LVM metadata, to the overlay rather than to the image. Any evaluation
  of evidence integrity has to state that the scratch file exists and is discarded.

### O8. Device-mapper linear passthrough with task-chosen names

Do not use LVM activation at all. Read LVM metadata read-only, translate each LV to a
device-mapper table, and create the mapping with a task-unique name:

```
offset_sectors = first_extent * pe_size / 512
length_sectors = (last_extent - first_extent + 1) * pe_size / 512

dmsetup create --readonly openrelik-<taskid>-<lv> \
  --table "0 <length_sectors> linear /dev/loopN <offset_sectors>"
```

Inputs come from `lvs -o lv_name,seg_start,seg_size,segtype,seg_pe_ranges` and
`vg_extent_size`. `seg_pe_ranges` is `<pv>:<first extent>-<last extent>`; the LVM
mailing list shows both `devices` (with `(start extent)` in parentheses) and
`seg_pe_ranges` (`/dev/dm-0:312-1733`), and `lvmraid(7)` shows the same form for
linear and striped LVs.

**Addresses:** C2 and C3 by not using LVM's naming; C4 by never activating; C5
entirely; C6 by never writing metadata; C7 because there is no VG state to unwind;
C9 partially, since each task owns its device.

**Caveats:**
- Only `linear` and `striped` segments are expressible this way. Thin pools,
  snapshots, cache, RAID and encrypted LVs are not, and would need separate handling
  or stay out of scope.
- The extent arithmetic is written by us. An off-by-one in the inclusive end or a
  wrong PE size presents the analyst with wrong bytes rather than an error. Needs a
  test that compares the generated table against the table LVM produces for the same
  LV.
- The device named in `seg_pe_ranges` may not be the path we mapped (LVM may report a
  different alias for the same device), so the reported device needs resolving before
  use.
- Two loop devices over the same image still trigger duplicate-PV handling for the
  metadata queries (C4), so `--devices` scoping is still needed for `lvs`.
- Adds a dependency on `dmsetup` and `/dev/mapper` reachability, but requests no
  locks and no reference counting.
- Mode of a created device must be confirmed read-only at both the device-mapper and
  the mount level.

### O9. `dmsetup rename` after activation

Activate with LVM, then rename the device-mapper device to a unique name.

**Addresses:** C2 in principle.

**Caveats:**
- Reported as unsafe by the LVM developers: anything that opened the device under the
  old name still believes the old name exists, name reuse races, and the interaction
  with udev symlink generation is described as "nearly impossible to synchronize this
  properly".
- LVM's metadata still records the original names, so later `vgchange -an` looks for
  a device-mapper name that no longer exists.
- Not supported.

### O10. Verify identity before mounting

Regardless of which activation approach is used, confirm that the device about to be
mounted belongs to the expected image. LVM sets the device-mapper UUID to the VG UUID
concatenated with the LV UUID — "the kernel UUID is just a concatenation of the
volume group and logical volume UUIDs" — observable as
`UUID: LVM-<32 chars><32 chars>`, where the first 32 characters are shared by all LVs
of one VG.

```
dmsetup info -c -o uuid <vgname>-<lvname>
```

Compare the first 32 characters with the `vg_uuid` from `pvs`. On a mismatch, refuse
to mount.

**Addresses:** the case where a name-based path such as `/dev/mapper/ubuntu-root`
resolves to another task's or the host's device. This is the only measure found that
detects that condition at all.

**Caveats:**
- A check, not a prevention. It turns silent wrong evidence into an error.
- Assumes the concatenation format, which should be confirmed against the LVM
  version shipped in the worker images.

### O11. Private LVM configuration per task

Run LVM commands with `LVM_SYSTEM_DIR` pointing at a task-private configuration
directory, containing a `devices/filter` limited to this task's device and, where
`use_devicesfile` is enabled, a private `system.devices`. Optionally `--nohints`.

**Addresses:** the shared-state part of O2 — the hints file, the cache, and the
devices file.

**Caveats:**
- Does not affect device-mapper names, duplicate-PV detection or activation
  collisions.
- Adds a configuration directory per task to create and remove.
- Behaviour differs by LVM version, since the devices file is recent and older
  versions use `/etc/lvm/cache`.
- Not tested here.

### O12. Linux namespaces or container isolation

Run LVM inside a private mount, PID or network namespace, or give each worker its own
container boundary.

**Addresses:** nothing in C1–C5.

**Caveats:**
- Device-mapper devices are kernel-global objects. A mount namespace can hide `/dev`
  entries, but the devices and their names still exist in the kernel and still
  collide. `dmsetup` in a privileged container operates on the host's device-mapper.
- Requires a privileged container and access to `/dev/loop*`, `/dev/nbd*` and
  `/dev/mapper`, which the workers already have; that access is the cause of the
  problem, not a fix for it.
- This reasoning was not tested. It follows from device-mapper being a single kernel
  subsystem and is testable in one container.

### O13. Parse LVM metadata in userspace, no kernel devices

Implement LVM2 metadata parsing and LV→PV extent mapping in Python, or use an
existing library. The Sleuth Kit and Autopsy take this route for volume systems, and
Dissect (`dissect.target`) parses LVM2 metadata in Python.

**Addresses:** C1–C9 by not using kernel device-mapper or the LVM tools at all.

**Caveats:**
- Reimplements an on-disk format, with the correctness and maintenance cost that
  carries.
- Mounting still needs kernel block devices, so a userspace mapping has to be
  materialised as something mountable (loop with offset, or device-mapper), bringing
  back device creation, though with names we choose.
- Adding a dependency to the worker images needs checking against the worker library
  constraints.
- Not evaluated in this research beyond the existence of prior art.

## Comparison

`Y` = the option addresses the challenge. `P` = partially, with the caveat noted
above. `-` = does not address it.

| Option | C1 same image | C2 DM name clash | C3 name control | C4 duplicate PV | C5 duplicate VG name | C6 read-only | C7 teardown order | C8 host VGs | C9 loop recycle | C10 NODENAME | C11 partial VG | Writes image | Extra kernel state | New dep |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| O1 name activation (today) | - | - | - | - | - | - | - | - | - | - | - | no | none | none |
| O2 `--devices` scoping | - | - | - | P | P | - | - | P | - | - | - | no | none | none |
| O3 UUID addressing | - | - | - | - | P | - | - | - | - | - | - | no | none | none |
| O4 host name lease | - | Y | - | - | Y | - | - | P | - | P | - | no | none | none |
| O5 refcount sharing | Y | - | - | P | - | P | - | - | - | P | - | no | none | none |
| O6 CoW + `vgrename` | - | Y | Y | - | Y | Y | P | P | - | - | - | overlay only | dm snapshot, COW loop, scratch | `dmsetup` |
| O7 CoW + `vgimportclone` | P | Y | Y | Y | Y | Y | P | P | - | - | - | overlay only | dm snapshot, COW loop, scratch | `dmsetup` |
| O8 dm-linear passthrough | P | Y | Y | P | Y | Y | Y | P | P | - | P | no | dm devices only | `dmsetup` |
| O9 `dmsetup rename` | - | P | Y | - | P | - | - | - | - | - | - | no | renamed dm device | `dmsetup` |
| O10 identity check | - | - | - | - | Y | - | - | Y | - | - | - | no | none | none |
| O11 private LVM config | - | - | - | - | - | - | - | P | - | - | - | no | none | none |
| O12 namespaces | - | - | - | - | - | - | - | - | - | - | - | no | none | none |
| O13 userspace parsing | Y | Y | Y | Y | Y | Y | Y | Y | Y | - | P | no | dm or loop per LV | Python lib or own parser |

Combinations examined in conversation, with what the combination changes relative to
its parts:

| Combination | Adds |
| --- | --- |
| O2 + O4 | Host VGs invisible to queries, same-name images serialized, readable error |
| O2 + O5 | Same-image sharing without duplicate-PV confusion on queries |
| O2 + O4 + O5 + O10 | Covers C4, C5, C8 and detects the name-path ambiguity; needs lease renewal, a holder set and a reconciler |
| O2 + O8 | Unique names and no activation; `--devices` still needed for metadata queries |

## What could not be verified

- Whether LVM enumerates the partitions of a device named in `--devices`.
- The exact device-mapper UUID concatenation format on the LVM version shipped in
  the worker images (LVM 2.03.x on Ubuntu 24.04), though the format is described in
  the sources below.
- Whether `lvs` on a VG read through a CoW overlay reports the overlay device, the
  loop device or another alias in `seg_pe_ranges`.
- Behaviour of `vgimportclone` on a CoW overlay built over a read-only loop device.
- Real-world frequency of VG name collisions in OpenRelik deployments, and how often
  two tasks mount the same image at the same time.
- None of the options was exercised against LVM on a test host in this research. The
  integration tests in the branch need root, loop/NBD devices and the `lvm2` package,
  which were not available.

## Questions a prototype would answer

- O2: does `--devices /dev/loop0` expose `loop0p1`, and does activation then succeed
  or report a missing PV?
- O8: does the generated table match `dmsetup table` for the same LV activated by
  LVM, across linear, striped and multi-segment LVs?
- O4/O5: with two `BlockDevice` instances on one image and two on two same-named
  images, what does each observe at activation, and does the reconciler recover from
  a killed holder?
- O10: does the device-mapper UUID prefix match `pvs -o vg_uuid` for every LV of a
  VG, on the worker image base?

## Sources

LVM documentation and manuals:

- `vgchange(8)`, lvm2 2.03.31 — https://manpages.debian.org/trixie/lvm2/vgchange.8.en.html
- `vgrename(8)` — https://manpages.debian.org/trixie/lvm2/vgrename.8.en.html
- `vgimportclone(8)` — https://manpages.debian.org/trixie/lvm2/vgimportclone.8.en.html
- `lvm.conf(5)` — https://www.daemon-systems.org/man/lvm.conf.5.html
- `lvmraid(7)`, PE ranges for linear and striped LVs — https://manpages.ubuntu.com/manpages/focal/en/man7/lvmraid.7.html
- Red Hat LVM administration, `dmsetup` chapter (device naming and UUID) — https://docs.huihoo.com/redhat/rhel6/en-US/html/Logical_Volume_Manager_Administration/dmsetup.html
- Red Hat, duplicate PV troubleshooting — https://docs.redhat.com/ja/documentation/red_hat_enterprise_linux/7/html/logical_volume_manager_administration/duplicate_pv_multipath#duplicate_single_paths
- Dell EMC PowerPath guide, `allow_changes_with_duplicate_pvs` — https://dl.dell.com/content/manual51097957-dell-emc-powerpath-for-linux-7-4-and-minor-releases-installation-and-administration-guide.pdf
- "LVM Found duplicate PV" (duplicate handling and hard failure) — https://www.netdata.cloud/guides/lvm/lvm-found-duplicate-pv/

Behaviour reports:

- LVM FAQ, "Found duplicate PV ... using /dev/loop2 not /dev/loop1" — http://sourceware.org/lvm2/wiki/FrequentlyAskedQuestions/FoundDuplicatePV
- Ubuntu bug 2023970, two VGs named `ubuntu-vg` with different UUIDs, `device-mapper: create ioctl ... Device or resource busy` — https://bugs.launchpad.net/ubuntu/+source/ubiquity/+bug/2023970
- linux-lvm, duplicate VG name precedence and `vgchange -an <uuid>` failing — https://marc.info/?l=linux-lvm&m=129261791024217&q=raw
- linux-lvm, `vgrename` needs metadata writes, impossible on a read-only device — http://www.mail-archive.com/linux-lvm@lists.linux.dev/msg00158.html
- linux-lvm, `dmsetup rename` and udev synchronisation — https://listman.redhat.com/archives/linux-lvm/2015-June/023191.html
- linux-lvm, `devices` and `seg_pe_ranges` output format — https://listman.redhat.com/archives/linux-lvm/2008-August/018392.html
- How Linux Works, kernel device-mapper UUID is the concatenation of VG and LV UUIDs — https://fliphtml5.com/dbzxr/klna/133/
- `dmsetup info -C` output example showing `LVM-<uuid>` — https://insights-core.readthedocs.io/en/dev/shared_parsers_catalog/dmsetup.html

Prior art:

- Dissect target, LVM2 support — https://github.com/fox-it/dissect.target
- The Sleuth Kit volume system — https://github.com/sleuthkit/sleuthkit

Code in this repository:

- `libs/worker-common/openrelik_worker_common/mount_utils.py` (`setup` 114, `_get_hostname` 219, `_get_free_nbd_device` 232, `LOCK_TIMEOUT_SECONDS` 70, `redis_client` creation 145, `_parse_partitions` 488, `_is_lvm2_member` 598, `_get_vg_name` 634, `_activate_volume_group` 661, `_get_logical_volumes` 689, `_get_lvm_mount_targets` 718, `_deactivate_volume_groups` 752, `umount` 935)
- `workers/*/Dockerfile` — Celery concurrency, `lvm2` package
