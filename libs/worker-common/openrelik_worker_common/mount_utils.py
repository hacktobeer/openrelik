# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import glob
import json
import logging
import os
import pathlib
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import weakref

from redis.exceptions import LockError, RedisError
from uuid import uuid4

import redis

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class NoFilesystemError(RuntimeError):
    """Raised when a device exists but has no detectable filesystem signature.

    blkid exits with code 2 both for devices without a filesystem signature (e.g.
    an unformatted logical volume) and for devices that do not exist. This
    exception is raised for the former case only, so that callers can treat an
    unformatted device as "nothing to mount" while genuine blkid errors and
    missing devices still surface as a plain RuntimeError.
    """


class BlockDevice:
    """BlockDevice provides functionality to map a disk image file to block devices
    and mount them. The default minimum partition size that gets mounted is 100MB.
    NOTE: If running in a container the container needs:
    * to be privileged (due to mounting)
    * needs access to /dev/loop* and /dev/nbd* devices
    * sudo, fdisk, qemu-utils and ntfs-3g packages installed (debian)
    * the lvm2 package (pvs, lvs and dmsetup) installed to mount LVM images

    Usage:
        ```
        try:
            bd = BlockDevice('/folder/path_to_disk_image.dd', min_partition_size=1)
            bd.setup()
            mountpoints = bd.mount()
            # Do the things you need to do :)
        except:
            # Handle your errors here.
        finally:
            bd.umount()
    """

    MIN_PARTITION_SIZE_BYTES = 100 * 1024 * 1024  #: Default 100 MB
    MAX_NBD_DEVICES = 10  #: Default 10
    LOCK_TIMEOUT_SECONDS = 6 * 60 * 60  #: Default 6 hours
    LOCK_RENEW_INTERVAL_SECONDS = 60 * 60  #: Renew every 1 hour while mounted
    MAX_MOUNTPATH_SIZE = 500  #: Default 500
    DM_READY_TIMEOUT_SECONDS = 2.0  #: Wait for a new dm device to be readable
    DM_READY_POLL_SECONDS = 0.05  #: Poll interval while waiting for a dm device
    DM_FSTYPE_ATTEMPTS = 3  #: blkid attempts on a new dm device
    DM_FSTYPE_RETRY_SECONDS = 0.1  #: Delay between blkid attempts

    def __init__(
        self,
        image_path: str,
        min_partition_size: int = MIN_PARTITION_SIZE_BYTES,
        max_mountpath_size: int = MAX_MOUNTPATH_SIZE,
    ):
        """Initialize BlockDevice class instance.

        Args:
            image_path (str): path to the image file to map and mount.
            min_partition_size (int): minimum partition size, default MIN_PARTITION_SIZE_BYTES
            max_mountpath_size (int): maximum root mount path length, default MAX_MOUNTPATH_SIZE
        """
        self.original_image_path = image_path
        self.image_path = image_path
        self.min_partition_size = min_partition_size
        self.blkdevice = None
        self.blkdeviceinfo = None
        self.partitions = []
        self.mountpoints = []
        self.dm_devices: list[str] = []
        self._dm_prefix = f"openrelik-{uuid4().hex[:12]}"
        self._dm_index = 0
        self.mountroot = "/mnt"
        self.max_mountpath_size = max_mountpath_size
        self.supported_fstypes = [
            "dos",
            "xfs",
            "ext2",
            "ext3",
            "ext4",
            "ntfs",
            "vfat",
            "btrfs",
        ]
        self.supported_qcowtypes = ["qcow3", "qcow2", "qcow"]
        self.supported_ewftypes = ["e01", "ex01"]
        self.ewf_mount_path = None

        self.REDIS_URL = os.getenv("REDIS_URL") or "redis://localhost:6379/0"
        self.redis_client = None
        self.redis_lock = None
        self._lock_renew_stop = threading.Event()
        self._lock_renew_thread: threading.Thread | None = None
        self._lock_renew_finalizer: weakref.finalize | None = None

    @staticmethod
    def _renew_lock_loop(
        bd_ref: "weakref.ReferenceType[BlockDevice]",
        stop_event: threading.Event,
        interval: float,
    ) -> None:
        while not stop_event.wait(interval):
            bd = bd_ref()
            lock = bd.redis_lock if bd is not None else None
            del bd
            if not lock:
                break
            try:
                lock.reacquire()
                logger.debug(f"Renewed Redis lock: {lock.name}")
            except LockError as err:
                logger.warning(f"Failed to reacquire Redis lock {lock.name}: {err}")
                break
            except Exception as err:
                logger.warning(f"Error renewing Redis lock {lock.name}: {err}")
            finally:
                del lock

    def _start_lock_renewal(self) -> None:
        stop_event = self._lock_renew_stop
        stop_event.clear()
        self._lock_renew_finalizer = weakref.finalize(self, stop_event.set)
        self._lock_renew_thread = threading.Thread(
            target=self._renew_lock_loop,
            args=(weakref.ref(self), stop_event, self.LOCK_RENEW_INTERVAL_SECONDS),
            name="openrelik-nbd-lock-renew",
            daemon=True,
        )
        self._lock_renew_thread.start()

    def _stop_lock_renewal(self) -> None:
        if self._lock_renew_finalizer is not None:
            self._lock_renew_finalizer.detach()
            self._lock_renew_finalizer = None
        self._lock_renew_stop.set()
        if self._lock_renew_thread and self._lock_renew_thread.is_alive():
            self._lock_renew_thread.join(timeout=2.0)
        self._lock_renew_thread = None

    def _release_redis_lock(self) -> None:
        self._stop_lock_renewal()
        lock = self.redis_lock
        self.redis_lock = None
        if not lock:
            return
        try:
            lock.release()
            logger.info(f"Redis lock released: {lock.name}")
        except RedisError as err:
            logger.warning(f"Could not release Redis lock {lock.name}: {err}")

    def setup(self):
        """Setup BlockDevice instance

        The setup function will check if the required tools are available, setup the relevant
        block device (loop or nbd) depending on image format and scan the paritions available.
        """

        # Log minimum partitions size
        logger.info(
            f"Minimum partition size {self.min_partition_size} Bytes, partitions smaller will be ignored!"
        )

        # Check if image_path exists
        image_path = pathlib.Path(self.image_path)
        if not pathlib.Path.exists(image_path):
            raise RuntimeError(f"image_path does not exist: {self.image_path}")

        # Check if required tools are available
        self._required_tools_available()

        # Setup the block device
        ext = image_path.suffix.strip(".").lower()
        try:
            if ext in self.supported_ewftypes:
                self.image_path = self._ewfmount()
                image_path = pathlib.Path(self.image_path)
                ext = image_path.suffix.strip(".").lower()

            if ext in self.supported_qcowtypes:
                # Check required kernel modules only for disk image formats that use NBD.
                self._required_modules_loaded()
                self.redis_client = redis.Redis.from_url(self.REDIS_URL)
                self.blkdevice = self._nbdsetup()
            else:
                self.blkdevice = self._losetup()

            # Parse block device info
            self.blkdeviceinfo = self._blkinfo()

            # Parse partition information
            self.partitions = self._parse_partitions()
        except Exception:
            try:
                self._remove_dm_devices()
            except RuntimeError as cleanup_error:
                logger.error(
                    f"Error removing device-mapper devices after setup failure: {cleanup_error}"
                )
            if self.blkdevice:
                try:
                    self._detach_device()
                except RuntimeError as cleanup_error:
                    logger.error(
                        f"Error detaching block device after setup failure: {cleanup_error}"
                    )
            if self.ewf_mount_path:
                try:
                    self._ewfumount()
                except RuntimeError as cleanup_error:
                    logger.error(
                        f"Error cleaning up EWF mount after setup failure: {cleanup_error}"
                    )
            try:
                if self.blkdevice is None:
                    self._release_redis_lock()
                else:
                    self._stop_lock_renewal()
            except Exception as cleanup_error:
                logger.error(
                    f"Error releasing Redis lock after setup failure: {cleanup_error}"
                )
            raise

    def _losetup(self) -> str:
        """Map image file to loopback device using losetup.

        Returns:
            str: block device created by losetup

        Raises:
            RuntimeError: if there was an error running losetup.
        """
        losetup_command = [
            "sudo",
            "losetup",
            "--find",
            "--partscan",
            "--show",
            "--read-only",
            self.image_path,
        ]

        process = subprocess.run(
            losetup_command, capture_output=True, check=False, text=True
        )
        if process.returncode == 0:
            blkdevice = process.stdout.strip()
            logger.info(f"losetup: success creating {blkdevice} for {self.image_path}")
        else:
            logger.error(
                f"losetup: failed creating blockdevice for {self.image_path}: {process.stderr} {process.stdout}"
            )
            raise RuntimeError(f"Error: {process.stderr} {process.stdout}")

        return blkdevice

    def _get_hostname(self):
        """Return hostname from environment variable NODENAME or OS hostname. Can be used to
        get the hostname of the node the container is running on or the OS hostname if empty.

        Returns:
            str: hostname of node or container.
        """
        hostname = os.environ.get("NODENAME")
        if not hostname:
            hostname = socket.gethostname()

        return hostname

    def _get_free_nbd_device(self):
        """Find and lock free NBD device until unlocked or timeout.
        NOTE: if running this in a container (e.g. Docker or k8s) the NBD device assignment is
        done in kernel space. This means that the locks need to done on the kernel namespace level and
        not on the container level. To make sure this works you need to set the environment variable
        NODENAME on container startup to the name of the host the container runtime engine is running on.
        For k8s that is the Node and for Docker that is the actual host the docker engine runs on.

        Returns:
            str: NBD device name

        Raises:
            RuntimeError: if no free nbd device was found.
        """
        hostname = self._get_hostname()
        for device_number in range(self.MAX_NBD_DEVICES + 1):
            devname = f"/dev/nbd{device_number}"
            lock = self.redis_client.lock(
                name=f"{hostname}-{devname}",
                timeout=self.LOCK_TIMEOUT_SECONDS,
                blocking=False,
                thread_local=False,
            )
            if lock.acquire():
                self.redis_lock = lock
                self._start_lock_renewal()
                logger.info(
                    f"Redis lock succesfully set: {lock.name} for {hostname}-{devname}"
                )
                return devname

        raise RuntimeError("Error getting free NBD device: All NBD devices locked!")

    def _nbdsetup(self):
        """Map QCOW image file to NBD device using qemu-nbd and probe partitions.

        Returns:
            str: block device created by qemu-nbd

        Raises:
            RuntimeError: if there was an error running qemu-nbd or fdisk.
        """
        # Get and lock a free nbd device
        blkdevice = self._get_free_nbd_device()
        nbdsetup_command = [
            "sudo",
            "qemu-nbd",
            "--read-only",
            "--connect",
            blkdevice,
            self.image_path,
        ]

        process = subprocess.run(
            nbdsetup_command, capture_output=True, check=False, text=True
        )
        if process.returncode == 0:
            self.blkdevice = blkdevice
            logger.info(
                f"qemu-nbd: success creating {self.blkdevice} for {self.image_path}"
            )
        else:
            logger.error(
                f"qemu-nbd: failed creating {blkdevice} for {self.image_path}: {process.stderr} {process.stdout}"
            )
            raise RuntimeError(
                f"Error running qemu-nbd: {process.stderr} {process.stdout}"
            )

        # This sleep is needed for qemu-nbd to activate the nbd device
        time.sleep(0.2)

        # Probe partitions with fdisk
        fdisk_command = [
            "sudo",
            "fdisk",
            "-l",
            self.blkdevice.strip(),
        ]

        process = subprocess.run(
            fdisk_command, capture_output=True, check=False, text=True
        )
        if process.returncode == 0:
            logger.info(
                f"fdisk: success probing {self.blkdevice} for {self.image_path}"
            )
        else:
            logger.error(
                f"fdisk: failed probing {self.blkdevice} for {self.image_path}: {process.stderr} {process.stdout}"
            )
            raise RuntimeError(
                f"Error fdisk: failed probing: {process.stderr} {process.stdout}"
            )

        return self.blkdevice

    def _ewfmount(self) -> str:
        """Mount an EWF image and return the raw ewf1 image path.

        Returns:
            str: raw image path exposed by ewfmount.

        Raises:
            RuntimeError: if ewfmount is not available or fails.
        """
        if not shutil.which("ewfmount"):
            raise RuntimeError(
                "Missing required tool: ewfmount. Make sure ewf-tools is installed!"
            )

        self.ewf_mount_path = tempfile.mkdtemp(
            prefix="openrelik-ewf-", dir=self.mountroot
        )
        process = subprocess.run(
            ["ewfmount", self.image_path, self.ewf_mount_path],
            capture_output=True,
            check=False,
            text=True,
        )
        if process.returncode != 0:
            shutil.rmtree(self.ewf_mount_path, ignore_errors=True)
            self.ewf_mount_path = None
            raise RuntimeError(
                "ewfmount failed for "
                f"{self.image_path}: {process.stderr} {process.stdout}"
            )

        raw_image_path = os.path.join(self.ewf_mount_path, "ewf1")
        if not os.path.exists(raw_image_path):
            self._ewfumount()
            raise RuntimeError(
                f"ewfmount did not expose expected raw image: {raw_image_path}"
            )

        logger.info(f"ewfmount: success mounting {self.image_path}")
        return raw_image_path

    def _ewfumount(self) -> None:
        """Unmount an EWF FUSE mount and remove its mount directory."""
        if not self.ewf_mount_path:
            return

        unmount_commands = [
            ["fusermount3", "-u", self.ewf_mount_path],
            ["fusermount3", "-u", "-z", self.ewf_mount_path],
            ["fusermount", "-u", self.ewf_mount_path],
            ["fusermount", "-u", "-z", self.ewf_mount_path],
            ["sudo", "umount", self.ewf_mount_path],
            ["sudo", "umount", "-l", self.ewf_mount_path],
        ]

        last_error = ""
        time.sleep(0.2)
        for command in unmount_commands:
            if not shutil.which(command[0]):
                continue

            process = subprocess.run(
                command, capture_output=True, check=False, text=True
            )
            if process.returncode == 0:
                logger.info(f"ewfmount: success unmounting {self.ewf_mount_path}")
                shutil.rmtree(self.ewf_mount_path, ignore_errors=True)
                self.ewf_mount_path = None
                return
            last_error = f"{process.stderr} {process.stdout}"

        mount_path = self.ewf_mount_path
        raise RuntimeError(
            f"Error unmounting EWF image mount {mount_path}: {last_error}"
        )

    def _required_modules_loaded(self) -> None:
        """Checks if a required kernel module is loaded or if nbd devices exist.

        The following modules are checked:
        * nbd  (For mounting qcow disk images, either via /dev/nbd* or kernel module)

        Raises:
            RuntimeError: If nbd devices aren't present and the module isn't loaded.
        """
        # 1. Check if nbd devices already exist (compiled-in or already loaded)
        nbd_devices = glob.glob("/dev/nbd*")
        if nbd_devices:
            logger.info(
                f"Found {len(nbd_devices)} existing nbd device(s). Skipping kernel module check."
            )
            return

        # 2. Fallback to checking the kernel module if no devices exist
        for module in ["nbd"]:
            try:
                subprocess.check_call(
                    ["/usr/bin/grep", "-E", f"^{module}\\s", "/proc/modules"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except subprocess.CalledProcessError:
                raise RuntimeError(
                    f"Required kernel module {module} is not loaded. "
                    f"Load it with '/sbin/modprobe {module}' on the Host."
                )

    def _required_tools_available(self) -> bool:
        """Check if required cli tools are available.

        Required tools can be installed on Debian by adding apt installing the
        following packages:
        * fdisk
        * qemu-utils
        * ntfs-3g
        * sudo

        Returns:
            tuple: tuple of return bool and error message
        """
        tools = [
            "lsblk",
            "blkid",
            "blockdev",
            "mount",
            "qemu-nbd",
            "sudo",
            "fdisk",
            "ntfsinfo",
        ]
        missing_tools = [tool for tool in tools if not shutil.which(tool)]

        if missing_tools:
            raise RuntimeError(
                f"Missing required tools: {' '.join(missing_tools)}. Make sure you have the fdisk, qemu-utils and ntfs-3g packages installed!"
            )

        return True

    def _blkinfo(self) -> dict:
        """Extract device and partition information using blkinfo.

        Returns:
            dict: lsblk json serialized dict

        Raises:
            RuntimeError: if there was an error running lsblk or parsing the json output.
        """
        lsblk_command = ["sudo", "lsblk", "-ba", "-J", self.blkdevice]

        process = subprocess.run(
            lsblk_command, capture_output=True, check=False, text=True
        )
        if process.returncode == 0:
            try:
                lsblk_json_output = process.stdout.strip()
                blkdeviceinfo = json.loads(lsblk_json_output)
            except json.JSONDecodeError as e:
                logger.error(f"Error parsing lsblk json output: {lsblk_json_output}")
                raise RuntimeError(
                    f"Error parsing lsblk json output: {lsblk_json_output}: {e}"
                )
        else:
            logger.error(
                f"Error running lsblk on {self.blkdevice}: {process.stderr} {process.stdout}"
            )
            raise RuntimeError(f"Error lsblk: {process.stderr} {process.stdout}")

        logger.info(f"Success parsing lsblk info: {blkdeviceinfo}")
        return blkdeviceinfo

    def _parse_partitions(self) -> list:
        """Parse partition information from block device details.

        Logical volumes on LVM physical volumes are mapped to device-mapper
        devices and returned alongside ordinary partitions.

        Returns:
            list[str]: a list of partitions and mapped logical volume devices
        """
        partitions = []
        if "blockdevices" not in self.blkdeviceinfo:
            raise RuntimeError("_parse_partitions: self.blkdeviceinfo malformed")
        if len(self.blkdeviceinfo.get("blockdevices")) == 0:
            logger.warning("_parse_partitions: blkdeviceinfo.blockdevices had 0 length")
            return partitions
        bd = self.blkdeviceinfo.get("blockdevices")[0]
        children = bd.get("children") or []

        lvm_devices = self._get_lvm_devices(children)
        for child in children:
            partition = f"/dev/{child['name']}"
            if partition in lvm_devices:
                continue
            if self._is_important_partition(child):
                partitions.append(partition)

        if lvm_devices:
            partitions.extend(self._get_lvm_mount_targets(lvm_devices))

        return partitions

    def _get_lvm_devices(self, children: list | None = None) -> list[str]:
        """Return the LVM physical volume devices on the mapped image.

        A physical volume can be the whole disk or a partition. Partitions
        smaller than min_partition_size are not probed, matching the existing
        partition filter.

        Args:
            children (list | None): lsblk children of the mapped block device.

        Returns:
            list[str]: device paths of the image's LVM physical volumes.
        """
        bd = self.blkdeviceinfo.get("blockdevices", [{}])[0]
        if children is None:
            children = bd.get("children") or []

        if not children:
            # No partition table. The whole disk may be an LVM physical volume.
            if self._is_lvm2_member(self.blkdevice):
                return [self.blkdevice]
            return []

        devices = []
        for child in children:
            if child.get("size", 0) < self.min_partition_size:
                continue
            partition = f"/dev/{child['name']}"
            if self._is_lvm2_member(partition):
                devices.append(partition)

        return devices

    def _is_supported_fs(self, devname: str):
        """Returns True if the path points to a block device that contains a filesystem of supported type.

        Args:
            devname (str): block device or partitions device name.

        Returns:
            boolean: True if the fstype is supported

        """
        fs_type = self._get_fstype(devname)
        if fs_type == "":
            logger.warning(f"Ignoring partition {devname} as fs type not available!")
            return False

        if fs_type not in self.supported_fstypes:
            logger.warning(
                f"Ignoring partition {devname} as fs type {fs_type} not supported!"
            )
            return False

        return True

    def _is_important_partition(self, partition: dict):
        """Decides if we will process a partition. We process the partition if:
        * > 100Mbyte in size
        * contains a filesystem type ext*, dos, vfat, xfs, ntfs

        Args:
            partition (dict): Partition details from lsblk.

        Returns:
            bool: True or False for importance of partition.
        """
        if partition["size"] < self.min_partition_size:
            logger.info(
                f"Ignoring partion {partition['name']} as size < {self.min_partition_size}"
            )
            return False

        return self._is_supported_fs(f"/dev/{partition['name']}")

    def _get_fstype(self, devname: str):
        """Analyses the file system type of a block device or partition.

        Args:
            devname (str): block device or partitions device name.

        Returns:
            str: The filesystem type.

        Raises:
          NoFilesystemError: If the device exists but has no filesystem signature.
          RuntimeError: If there was an error running blkid.
        """
        blkid_command = ["sudo", "blkid", "-s", "TYPE", "-o", "value", f"{devname}"]

        process = subprocess.run(
            blkid_command, capture_output=True, check=False, text=True
        )
        if process.returncode == 0:
            return process.stdout.strip()

        # blkid exits with code 2 for devices without a filesystem signature, but
        # also for devices that do not exist. Only treat the device as unformatted
        # when the device node is actually present.
        if process.returncode == 2 and os.path.exists(devname):
            logger.warning(f"No filesystem found on {devname}")
            raise NoFilesystemError(f"No filesystem found on {devname}")

        logger.error(
            f"Error running blkid on {devname}: {process.stderr} {process.stdout}"
        )
        raise RuntimeError(
            f"Error running blkid on {devname}: {process.stderr} {process.stdout}"
        )

    def _is_lvm2_member(self, devname: str) -> bool:
        """Check if a block device is an LVM physical volume.

        Args:
            devname (str): block device or partition device name.

        Returns:
            bool: True if the device is an LVM2 physical volume.
        """
        try:
            return self._get_fstype(devname) == "LVM2_member"
        except NoFilesystemError:
            # A device without a filesystem signature is not an LVM member.
            return False

    def _required_lvm_tools_available(self) -> bool:
        """Check if the required LVM cli tools are available.

        The tools can be installed on Debian by installing the lvm2 package.

        Returns:
            bool: True if all required LVM tools are available.

        Raises:
            RuntimeError: If one or more required LVM tools are missing.
        """
        tools = ["pvs", "lvs", "dmsetup"]
        missing_tools = [tool for tool in tools if not shutil.which(tool)]

        if missing_tools:
            raise RuntimeError(
                f"Missing required LVM tools: {' '.join(missing_tools)}. Make sure the lvm2 package is installed!"
            )

        return True

    def _lvm_report(
        self, tool: str, fields: list[str], devices: list[str], segments: bool = False
    ) -> list[dict]:
        """Run a read-only LVM report scoped to the given devices.

        Args:
            tool (str): LVM reporting tool, "pvs" or "lvs".
            fields (list[str]): report fields to return.
            devices (list[str]): physical volume devices to expose to the tool.
            segments (bool): add --segments to an lvs report.

        Returns:
            list[dict]: report rows.

        Raises:
            RuntimeError: If the command failed or its JSON could not be parsed.
        """
        command = ["sudo", tool]
        if segments:
            command.append("--segments")
        command.extend(
            [
                "--noheadings",
                "--units",
                "b",
                "--nosuffix",
                "--reportformat",
                "json",
                "--nohints",
                "--devices",
                ",".join(devices),
                "-o",
                ",".join(fields),
            ]
        )

        process = subprocess.run(command, capture_output=True, check=False, text=True)
        if process.returncode != 0:
            logger.error(
                f"Error running {tool} on {','.join(devices)}: {process.stderr} {process.stdout}"
            )
            raise RuntimeError(
                f"Error running {tool} on {','.join(devices)}: {process.stderr} {process.stdout}"
            )

        try:
            report = json.loads(process.stdout)
        except json.JSONDecodeError as error:
            logger.error(f"Error parsing {tool} JSON output: {process.stdout}")
            raise RuntimeError(
                f"Error parsing {tool} JSON output: {process.stdout}: {error}"
            )

        rows = []
        for section in report.get("report", []):
            for value in section.values():
                if isinstance(value, list):
                    rows.extend(value)
        return rows

    @staticmethod
    def _parse_pe_ranges(value: str) -> list[tuple[str, int, int]]:
        """Parse seg_pe_ranges output into (device, first_pe, last_pe) tuples."""
        return [
            (match.group(1), int(match.group(2)), int(match.group(3)))
            for match in re.finditer(r"([^,\s]+):(\d+)-(\d+)", value or "")
        ]

    def _build_lvm_table(
        self, lv: dict, segments: list[dict], pv_info: dict[str, dict]
    ) -> str | None:
        """Build a device-mapper table for a linear or striped LV.

        Args:
            lv (dict): logical volume report row.
            segments (list[dict]): segment report rows for the logical volume.
            pv_info (dict[str, dict]): physical volume rows keyed by device path.

        Returns:
            str | None: the table, or None when the LV cannot be mapped safely.
        """
        lv_name = lv.get("lv_name", "unknown")
        try:
            lv_size = int(lv["lv_size"])
            extent_size = int(segments[0]["vg_extent_size"])
        except (KeyError, IndexError, ValueError):
            logger.warning(f"Ignoring logical volume {lv_name}: incomplete LV metadata")
            return None

        ordered = sorted(
            segments, key=lambda segment: int(segment.get("seg_start", -1))
        )
        table = []
        expected_start = 0
        for segment in ordered:
            segtype = segment.get("segtype")
            try:
                seg_start = int(segment["seg_start"])
                seg_size = int(segment["seg_size"])
                stripe_size = int(segment.get("stripe_size", 0))
            except (KeyError, ValueError):
                logger.warning(
                    f"Ignoring logical volume {lv_name}: incomplete segment metadata"
                )
                return None

            if seg_start != expected_start:
                logger.warning(
                    f"Ignoring logical volume {lv_name}: segments are not contiguous"
                )
                return None

            ranges = self._parse_pe_ranges(segment.get("seg_pe_ranges", ""))
            if not ranges:
                logger.warning(
                    f"Ignoring logical volume {lv_name}: no physical extents reported"
                )
                return None

            if segtype == "linear":
                if len(ranges) != 1:
                    logger.warning(
                        f"Ignoring logical volume {lv_name}: linear segment has "
                        f"{len(ranges)} physical extent ranges"
                    )
                    return None
                device, first_pe, last_pe = ranges[0]
                pv = pv_info.get(device)
                if pv is None:
                    logger.warning(
                        f"Ignoring logical volume {lv_name}: physical volume {device} "
                        "is not part of this image"
                    )
                    return None
                if (last_pe - first_pe + 1) * extent_size != seg_size:
                    logger.warning(
                        f"Ignoring logical volume {lv_name}: extent range does not "
                        "match the segment size"
                    )
                    return None
                offset = int(pv["pe_start"]) + first_pe * extent_size
                if offset % 512 or seg_start % 512 or seg_size % 512:
                    logger.warning(
                        f"Ignoring logical volume {lv_name}: segment is not sector aligned"
                    )
                    return None
                table.append(
                    f"{seg_start // 512} {seg_size // 512} linear {device} {offset // 512}"
                )
            elif segtype == "striped":
                stripe_count = len(ranges)
                if not stripe_size or stripe_size % 512:
                    logger.warning(
                        f"Ignoring logical volume {lv_name}: invalid stripe size"
                    )
                    return None
                if seg_size % stripe_count:
                    logger.warning(
                        f"Ignoring logical volume {lv_name}: segment size is not "
                        "divisible by the stripe count"
                    )
                    return None
                area_size = seg_size // stripe_count
                entries = []
                for device, first_pe, last_pe in ranges:
                    pv = pv_info.get(device)
                    if pv is None:
                        logger.warning(
                            f"Ignoring logical volume {lv_name}: physical volume "
                            f"{device} is not part of this image"
                        )
                        return None
                    if (last_pe - first_pe + 1) * extent_size != area_size:
                        logger.warning(
                            f"Ignoring logical volume {lv_name}: extent range does "
                            "not match the stripe area size"
                        )
                        return None
                    offset = int(pv["pe_start"]) + first_pe * extent_size
                    if offset % 512 or area_size % 512:
                        logger.warning(
                            f"Ignoring logical volume {lv_name}: stripe is not "
                            "sector aligned"
                        )
                        return None
                    entries.append(f"{device} {offset // 512}")
                table.append(
                    f"{seg_start // 512} {seg_size // 512} striped {stripe_count} "
                    f"{stripe_size // 512} {' '.join(entries)}"
                )
            else:
                logger.warning(
                    f"Ignoring logical volume {lv_name}: segment type {segtype} is "
                    "not supported"
                )
                return None

            expected_start += seg_size

        if expected_start != lv_size:
            logger.warning(
                f"Ignoring logical volume {lv_name}: segments do not cover the LV size"
            )
            return None

        return "\n".join(table)

    def _new_dm_name(self) -> str:
        """Return a unique device-mapper name for this instance."""
        self._dm_index += 1
        return f"{self._dm_prefix}-{self._dm_index}"

    def _create_dm_device(self, name: str, table: str) -> None:
        """Create a read-only device-mapper device.

        Args:
            name (str): device-mapper name.
            table (str): device-mapper table.

        Raises:
            RuntimeError: If dmsetup failed.
        """
        command = [
            "sudo",
            "dmsetup",
            "create",
            "--readonly",
            "--addnodeoncreate",
            name,
            "--table",
            table,
        ]
        process = subprocess.run(command, capture_output=True, check=False, text=True)
        if process.returncode != 0:
            logger.error(
                f"Error creating device-mapper device {name}: {process.stderr} {process.stdout}"
            )
            raise RuntimeError(
                f"Error creating device-mapper device {name}: {process.stderr} {process.stdout}"
            )

        self.dm_devices.append(name)
        logger.info(f"Created device-mapper device {name}")

    def _wait_for_dm_device(self, path: str, expected_size: int) -> None:
        """Wait until a new device-mapper device is readable at the expected size.

        dmsetup create can return before the device node is present and the
        device is readable. blkid run in that window reports no filesystem.
        blockdev opens the device and reports its size, so a matching size is a
        cheap readiness check.

        Args:
            path (str): device-mapper device path.
            expected_size (int): expected device size in bytes.

        Raises:
            RuntimeError: If the device does not become ready in time.
        """
        deadline = time.monotonic() + self.DM_READY_TIMEOUT_SECONDS
        last_output = ""
        while True:
            process = subprocess.run(
                ["sudo", "blockdev", "--getsize64", path],
                capture_output=True,
                check=False,
                text=True,
            )
            last_output = f"{process.stderr} {process.stdout}"
            if process.returncode == 0:
                try:
                    if int(process.stdout.strip()) == expected_size:
                        return
                except ValueError:
                    pass

            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"Device-mapper device {path} did not become ready: {last_output}"
                )
            time.sleep(self.DM_READY_POLL_SECONDS)

    def _get_dm_fstype(self, path: str) -> str:
        """Return a new device-mapper device's filesystem type.

        blkid can still race with udev and the kernel under concurrent mounts,
        so a no-filesystem result or a blkid error is retried briefly before it
        is treated as final.

        Args:
            path (str): device-mapper device path.

        Returns:
            str: the filesystem type.

        Raises:
            NoFilesystemError: If the device has no filesystem after the retries.
            RuntimeError: If blkid fails after the retries.
        """
        last_error = None
        for attempt in range(self.DM_FSTYPE_ATTEMPTS):
            try:
                return self._get_fstype(path)
            except (NoFilesystemError, RuntimeError) as error:
                last_error = error
                if attempt + 1 < self.DM_FSTYPE_ATTEMPTS:
                    time.sleep(self.DM_FSTYPE_RETRY_SECONDS)

        raise last_error

    def _remove_dm_device(self, name: str) -> None:
        """Remove a device-mapper device created by this instance.

        Args:
            name (str): device-mapper name.

        Raises:
            RuntimeError: If dmsetup failed.
        """
        command = ["sudo", "dmsetup", "remove", "--retry", name]
        process = subprocess.run(command, capture_output=True, check=False, text=True)
        if process.returncode != 0:
            logger.error(
                f"Error removing device-mapper device {name}: {process.stderr} {process.stdout}"
            )
            raise RuntimeError(
                f"Error removing device-mapper device {name}: {process.stderr} {process.stdout}"
            )

        if name in self.dm_devices:
            self.dm_devices.remove(name)
        logger.info(f"Removed device-mapper device {name}")

    def _remove_dm_devices(self) -> None:
        """Remove all device-mapper devices created by this instance.

        All devices are attempted, so one failure does not leave the rest.
        A device is only removed from the tracked list once it is gone.

        Raises:
            RuntimeError: If one or more devices could not be removed.
        """
        errors = []
        for name in reversed(self.dm_devices.copy()):
            try:
                self._remove_dm_device(name)
            except RuntimeError as error:
                errors.append(str(error))

        if errors:
            raise RuntimeError("; ".join(errors))

    def _get_lvm_mount_targets(self, devices: list[str]) -> list[str]:
        """Map the supported logical volumes on the given physical volumes.

        The LVM commands are scoped to the image's own devices, so duplicate
        physical volumes on another container's loop device are invisible and
        no volume group is activated. Logical volumes without a filesystem, or
        with a layout that cannot be mapped safely, are skipped.

        Args:
            devices (list[str]): LVM physical volume devices of this image.

        Returns:
            list[str]: device-mapper device paths with a supported filesystem.

        Raises:
            RuntimeError: If the LVM tools are missing or an LVM or dmsetup
                command failed.
        """
        self._required_lvm_tools_available()

        pv_rows = self._lvm_report(
            "pvs",
            ["pv_name", "pv_uuid", "vg_name", "vg_uuid", "pe_start", "pv_size"],
            devices,
        )
        if not pv_rows:
            logger.warning(f"No LVM physical volume metadata found on {devices}")
            return []
        pv_info = {row["pv_name"]: row for row in pv_rows}

        seg_rows = self._lvm_report(
            "lvs",
            [
                "lv_name",
                "lv_uuid",
                "vg_name",
                "vg_uuid",
                "lv_size",
                "vg_extent_size",
                "segtype",
                "seg_start",
                "seg_size",
                "seg_pe_ranges",
                "stripe_size",
            ],
            devices,
            segments=True,
        )
        if not seg_rows:
            logger.warning(f"No LVM logical volume metadata found on {devices}")
            return []

        grouped: dict[tuple[str, str], list[dict]] = {}
        for row in seg_rows:
            key = (row.get("vg_uuid", ""), row.get("lv_uuid", ""))
            grouped.setdefault(key, []).append(row)

        mount_targets = []
        try:
            for (vg_uuid, lv_uuid), segments in grouped.items():
                lv = segments[0]
                table = self._build_lvm_table(lv, segments, pv_info)
                if not table:
                    continue

                name = self._new_dm_name()
                self._create_dm_device(name, table)
                path = f"/dev/mapper/{name}"
                try:
                    self._wait_for_dm_device(path, int(lv["lv_size"]))
                    fstype = self._get_dm_fstype(path)
                    if fstype and fstype in self.supported_fstypes:
                        mount_targets.append(path)
                        logger.info(
                            f"Mapped logical volume {vg_uuid}/{lv_uuid} to {path}"
                        )
                    elif fstype:
                        logger.warning(
                            f"Ignoring logical volume {path} as fs type {fstype} not supported!"
                        )
                        self._remove_dm_device(name)
                    else:
                        logger.warning(
                            f"Ignoring logical volume {path} as fs type not available!"
                        )
                        self._remove_dm_device(name)
                except NoFilesystemError as error:
                    # Unformatted logical volumes are expected and nothing to mount.
                    logger.warning(f"Ignoring logical volume {path}: {error}")
                    self._remove_dm_device(name)
        except Exception:
            try:
                self._remove_dm_devices()
            except RuntimeError as cleanup_error:
                logger.error(
                    f"Error removing device-mapper devices after LVM mapping failure: {cleanup_error}"
                )
            raise

        return mount_targets

    def _select_partitions_to_mount(self, partition_name: str = "") -> list:
        """Select partitions to mount.

        Args:
            partitions_name (str): Name of specific partition to mount.

        Returns:
            list: A list of partitions to mount.
        """
        to_mount = []

        if partition_name and partition_name not in self.partitions:
            logger.error(
                f"Error running mount: partition name {partition_name} not found"
            )
            raise RuntimeError(
                f"Error running mount: partition name {partition_name} not found"
            )

        if partition_name:
            # Mount the specific partition requested
            to_mount.append(partition_name)
        elif not self.partitions:
            # No partitions found, mount the whole block device
            if self._is_supported_fs(self.blkdevice):
                to_mount.append(self.blkdevice)
        elif self.partitions:
            # Mount all detected partitions
            to_mount = self.partitions

        return to_mount

    def _get_mount_path(self) -> str:
        """Generates a mount path using max_mountpath_size.

        Returns:
            str: The generated mount path.

        Raises:
          RuntimeError: If the max_mountpath_size is too small.
        """
        if (
            self.max_mountpath_size <= len(self.mountroot) + 1
        ):  # as we add a "/" in between root and the uuid part
            raise RuntimeError(
                f"Error generating mount path: the max_mount_path size ({self.max_mountpath_size}) is too short, please choose a larger maximum mountpath size, minimum is self.mountroot + 1"
            )

        max_uuid_size = (
            self.max_mountpath_size - len(self.mountroot) - 1
        )  # as we add a "/" in between root and the uuid part
        uuid_path_part = uuid4().hex[:max_uuid_size]

        return f"{self.mountroot}/{uuid_path_part}"

    def mount(self, partition_name: str = ""):
        """Mounts a disk or one or more partititions on a mountpoint.

        Args:
            partitions_name (str): Name of specific partition to mount.

        Returns:
            list: A list of paths the disk/partitions have been mounted on.

        Raises:
          RuntimeError: If there was an error running mount.
        """
        to_mount = self._select_partitions_to_mount(partition_name)

        for mounttarget in to_mount:
            logger.info(f"Trying to mount {mounttarget}")
            mount_command = ["sudo", "mount"]
            fstype = self._get_fstype(mounttarget)

            if fstype == "xfs":
                mount_command.extend(["-o", "ro,norecovery"])
            elif fstype in ["ext2", "ext3", "ext4"]:
                mount_command.extend(["-o", "ro,noload"])
            else:
                mount_command.extend(["-o", "ro"])

            mount_command.append(mounttarget)

            mount_folder = self._get_mount_path()
            os.makedirs(mount_folder)

            mount_command.append(mount_folder)

            process = subprocess.run(
                mount_command, capture_output=True, check=False, text=True
            )
            if process.returncode == 0:
                logger.info(f"Mounted {mounttarget} to {mount_folder}")
                self.mountpoints.append(mount_folder)
            else:
                logger.error(
                    f"Error running mount on {mounttarget}: {process.stderr} {process.stdout}"
                )
                raise RuntimeError(
                    f"Error running mount on {mounttarget}: {process.stderr} {process.stdout}"
                )
        return self.mountpoints

    def _umount_all(self):
        """Umounts all registered mount_points.

        Returns: None

        Raises:
            RuntimeError: If there was an error running umount.
        """
        removed = []
        for mountpoint in self.mountpoints:
            umount_command = ["sudo", "umount", f"{mountpoint}"]

            process = subprocess.run(
                umount_command, capture_output=True, check=False, text=True
            )
            if process.returncode == 0:
                logger.info(f"umount {mountpoint} success")
                os.rmdir(mountpoint)
                removed.append(mountpoint)
            else:
                logger.error(
                    f"Error running umount on {mountpoint}: {process.stderr} {process.stdout}"
                )
                raise RuntimeError(
                    f"Error running umount on {mountpoint}: {process.stderr} {process.stdout}"
                )

        for mountpoint in removed:
            self.mountpoints.remove(mountpoint)

    def _detach_device(self):
        """Cleanup block devices for BlockDevice instance.

        Returns: None

        Raises:
            RuntimeError: If there was an error running losetup or qemu-nbd.
        """
        if "nbd" in self.blkdevice:
            command = ["sudo", "qemu-nbd", "--disconnect", self.blkdevice]
        else:
            command = ["sudo", "losetup", "--detach", self.blkdevice]

        process = subprocess.run(command, capture_output=True, check=False, text=True)
        if process.returncode == 0:
            logger.info(f"Detached {self.blkdevice} succes!")
            self.blkdevice = None
        else:
            logger.error(f"Detached {self.blkdevice} failed!")
            raise RuntimeError(
                f"Error detaching block device: {process.stderr} {process.stdout}"
            )

    def umount(self):
        """Unmounts all mounted file systems and detaches the block device.

        This method first attempts to unmount all file systems that were previously
        mounted by the `mount()` method. After successfully unmounting, it removes
        the device-mapper devices it created and then detaches the underlying block
        device (loop or NBD). The mappings must be removed first, otherwise the loop
        or NBD device stays busy. If a Redis lock was acquired for an NBD device,
        this lock is also released.

        Raises:
            RuntimeError: If unmounting any of the mount points fails, if removing
                          a device-mapper device fails, or if detaching the block
                          device fails.
        """
        try:
            self._umount_all()
            self._remove_dm_devices()
            if self.blkdevice:
                self._detach_device()
            if self.ewf_mount_path:
                self._ewfumount()
        finally:
            if self.blkdevice is None:
                self._release_redis_lock()
            else:
                self._stop_lock_renewal()
