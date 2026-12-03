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

import contextlib
import gc
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from redis.exceptions import ConnectionError as RedisConnectionError
from unittest.mock import patch

from fakeredis import FakeStrictRedis

from openrelik_worker_common import mount_utils


@unittest.skipIf(
    sys.platform != "linux",
    "Linux-only integration tests requiring loop/NBD devices and root/sudo privileges",
)
class Utils(unittest.TestCase):
    """Test the mount utils functions."""

    mountroot = "./mnt"
    ewf_image_path = "/mock/evidence.E01"
    redis_client = None

    @classmethod
    def setUpClass(self):
        # Setup fake redis client
        self.redis_client = FakeStrictRedis(server_type="redis")

    def SetUp(self):
        pass

    def assertFileExists(self, path):
        """Helper function to check if file exists."""
        if not Path(path).resolve().is_file():
            raise AssertionError(f"File does not exist: {path}")

    def assertFileDoesNotExists(self, path):
        """Helper function to check if file does not exists."""
        if Path(path).resolve().is_file():
            raise AssertionError(f"File exists: {path}")

    def assertFileIsReadOnly(self, path):
        """Helper function to check that a mounted file cannot be written."""
        if not os.statvfs(path).f_flag & os.ST_RDONLY:
            raise AssertionError(f"Mount is not read-only: {path}")
        with self.assertRaises(OSError):
            with open(path, "w") as handle:
                handle.write("openrelik")

    def test_BlkInfo(self):
        bd = mount_utils.BlockDevice("./test_data/image_vfat.img")
        bd.setup()
        devices = bd.blkdeviceinfo["blockdevices"]
        self.assertEqual(len(devices), 1)
        dev = dict(devices[0])
        # lsblk output varies by util-linux version: unmounted devices report
        # "mountpoints": [null] on older releases and [] on newer ones.
        self.assertIn(dev.pop("mountpoints", []), ([], [None]))
        # The loop number depends on what the host has free, so compare against
        # the device losetup actually allocated.
        self.assertEqual(dev["name"], os.path.basename(bd.blkdevice))
        self.assertRegex(dev["maj:min"], r"^7:\d+$")
        self.assertFalse(dev["rm"])
        self.assertEqual(dev["size"], 1048576)
        self.assertTrue(dev["ro"])
        self.assertEqual(dev["type"], "loop")
        bd.umount()

    @patch("openrelik_worker_common.mount_utils.BlockDevice._losetup")
    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_BlkInfoError(self, mock_subprocess, mock_losetup):
        mock_losetup.return_value = "/dev/loop0"
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="this is not valid JSON", returncode=0
        )
        with self.assertRaises(RuntimeError):
            mount_utils.BlockDevice("./test_data/image_vfat.img").setup()

        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stderr="device not found /dev/loop0", returncode=1
        )
        with self.assertRaises(RuntimeError) as e:
            mount_utils.BlockDevice("./test_data/image_vfat.img").setup()
        self.assertEqual(
            str(e.exception),
            "Error lsblk: device not found /dev/loop0 None",
        )

    def test_GetFsTypeVfat(self):
        bd = mount_utils.BlockDevice("./test_data/image_vfat.img")
        bd.setup()
        self.assertEqual(bd._get_fstype(bd.blkdevice), "vfat")

    def test_GetFsTypeExt4MultiplePartitions(self):
        bd = mount_utils.BlockDevice("./test_data/image_with_partitions.img")
        bd.setup()
        for partition in bd.partitions:
            t = bd._get_fstype(partition.strip())
            self.assertEqual(t, "ext4")

    @patch("openrelik_worker_common.mount_utils.BlockDevice._get_hostname")
    @patch("openrelik_worker_common.mount_utils.redis.Redis.from_url")
    @patch.object(mount_utils.BlockDevice, "_is_important_partition")
    def test_GetFreeNbDevice(self, mock_partition, mock_redisclient, mock_get_hostname):
        mock_partition.return_value = True
        mock_redisclient.return_value = self.redis_client
        mock_get_hostname.return_value = "random_host_name"

        bd = mount_utils.BlockDevice("./test_data/image_with_partitions.qcow2")
        bd.setup()
        self.assertEqual(bd.blkdevice, "/dev/nbd0")
        self.assertIsNotNone(bd.redis_lock)
        self.assertEqual(bd.redis_lock.name, "random_host_name-/dev/nbd0")
        self.assertEqual(
            bd.redis_client.get("random_host_name-/dev/nbd0"), bd.redis_lock.local.token
        )

        bd2 = mount_utils.BlockDevice("./test_data/image_with_partitions.qcow2")
        bd2.setup()
        self.assertEqual(bd2.blkdevice, "/dev/nbd1")
        self.assertIsNotNone(bd2.redis_lock)
        self.assertEqual(bd2.redis_lock.name, "random_host_name-/dev/nbd1")
        self.assertEqual(
            bd2.redis_client.get("random_host_name-/dev/nbd1"),
            bd2.redis_lock.local.token,
        )

        bd._release_redis_lock()
        self.assertIsNone(bd.redis_client.get("random_host_name-/dev/nbd0"))
        bd2._release_redis_lock()
        self.assertIsNone(bd2.redis_client.get("random_host_name-/dev/nbd1"))

    @patch("openrelik_worker_common.mount_utils.BlockDevice._get_hostname")
    @patch("openrelik_worker_common.mount_utils.redis.Redis.from_url")
    @patch.object(mount_utils.BlockDevice, "_is_important_partition")
    def test_GetFreeNbDeviceNoDevicesAvailable(
        self, mock_partition, mock_redisclient, mock_get_hostname
    ):
        mock_partition.return_value = True
        mock_redisclient.return_value = self.redis_client
        mock_get_hostname.return_value = "random_host_name"

        # lock all devices
        for device_number in range(mount_utils.BlockDevice.MAX_NBD_DEVICES + 1):
            devname = f"/dev/nbd{device_number}"
            lock = self.redis_client.lock(
                name=f"random_host_name-{devname}",
                timeout=mount_utils.BlockDevice.LOCK_TIMEOUT_SECONDS,
                blocking=False,
            )
            lock.acquire()

        with self.assertRaises(RuntimeError) as e:
            bd = mount_utils.BlockDevice("./test_data/image_with_partitions.qcow2")
            bd.setup()
        self.assertEqual(
            str(e.exception),
            "Error getting free NBD device: All NBD devices locked!",
        )

    @patch("openrelik_worker_common.mount_utils.socket.gethostname")
    def test_GetHostNameSocket(self, mock_socket):
        mock_socket.return_value = "myhostname"
        hostname = mount_utils.BlockDevice._get_hostname(None)
        self.assertEqual(hostname, "myhostname")

    @patch("openrelik_worker_common.mount_utils.os.environ.get")
    def test_GetHostNameENV(self, mock_env):
        mock_env.return_value = "mynodename"
        hostname = mount_utils.BlockDevice._get_hostname(None)
        self.assertEqual(hostname, "mynodename")

    @patch.object(mount_utils.BlockDevice, "_is_important_partition")
    @patch.object(mount_utils.BlockDevice, "_get_free_nbd_device")
    def test_NbdSetup(self, mock_nbd, mock_important):
        mock_nbd.return_value = "/dev/nbd0"
        mock_important.return_value = False

        bd = mount_utils.BlockDevice("./test_data/image_with_partitions.qcow2")
        bd.setup()
        self.assertEqual(bd.blkdevice, "/dev/nbd0")
        bd.umount()

    def test_LoSetup(self):
        bd = mount_utils.BlockDevice("./test_data/image_vfat.img")
        bd.setup()
        self.assertTrue(bd.blkdevice.startswith("/dev/loop"))
        self.assertTrue(os.path.exists(bd.blkdevice))
        bd.umount()
        self.assertIsNone(bd.blkdevice)

    def test_LoSetupFail(self):
        with self.assertRaises(RuntimeError) as e:
            mount_utils.BlockDevice("imagedoesnotexist").setup()
        self.assertEqual(
            str(e.exception),
            "image_path does not exist: imagedoesnotexist",
        )

    def test_MountLVM2MemberUnformattedLV(self):
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        bd.setup()
        # The logical volume has no filesystem, so its mapping is created,
        # probed, and removed during setup.
        self.assertEqual(bd.dm_devices, [])
        bd.mountroot = self.mountroot
        bd.mount()
        self.assertEqual(bd.mountpoints, [])
        bd.umount()
        self.assertEqual(bd.dm_devices, [])

    def test_MountLVMWholeDiskExt4(self):
        bd = mount_utils.BlockDevice("./test_data/image_lvm_whole_ext4.img")
        bd.setup()
        bd.mountroot = self.mountroot
        bd.mount()

        self.assertEqual(len(bd.dm_devices), 1)
        self.assertEqual(len(bd.mountpoints), 1)
        for folder in bd.mountpoints:
            self.assertFileExists(f"{folder}/testfile.txt")
            self.assertFileIsReadOnly(f"{folder}/testfile.txt")

        bd.umount()
        self.assertEqual(bd.dm_devices, [])

    def test_MountLVMPartitionExt4(self):
        bd = mount_utils.BlockDevice(
            "./test_data/image_lvm_partition_ext4.img", min_partition_size=1
        )
        bd.setup()
        bd.mountroot = self.mountroot
        bd.mount()

        self.assertEqual(len(bd.dm_devices), 1)
        self.assertEqual(len(bd.mountpoints), 1)
        for folder in bd.mountpoints:
            self.assertFileExists(f"{folder}/testfile.txt")
            self.assertFileIsReadOnly(f"{folder}/testfile.txt")

        bd.umount()
        self.assertEqual(bd.dm_devices, [])

    @patch.object(mount_utils.BlockDevice, "_get_free_nbd_device")
    def test_MountLVMWholeDiskQcow2(self, mock_nbd):
        mock_nbd.return_value = "/dev/nbd0"

        bd = mount_utils.BlockDevice("./test_data/image_lvm_whole_ext4.qcow2")
        bd.setup()
        bd.mountroot = self.mountroot
        bd.mount()

        self.assertEqual(len(bd.dm_devices), 1)
        self.assertEqual(len(bd.mountpoints), 1)
        for folder in bd.mountpoints:
            self.assertFileExists(f"{folder}/testfile.txt")
            self.assertFileIsReadOnly(f"{folder}/testfile.txt")

        bd.umount()
        self.assertEqual(bd.dm_devices, [])

    def test_MountLVMStripedExt4(self):
        bd = mount_utils.BlockDevice(
            "./test_data/image_lvm_striped_ext4.img", min_partition_size=1
        )
        bd.setup()
        bd.mountroot = self.mountroot
        bd.mount()

        self.assertEqual(len(bd.dm_devices), 1)
        self.assertEqual(len(bd.mountpoints), 1)
        for folder in bd.mountpoints:
            self.assertFileExists(f"{folder}/testfile.txt")
            self.assertFileIsReadOnly(f"{folder}/testfile.txt")

        bd.umount()
        self.assertEqual(bd.dm_devices, [])

    def test_ConcurrentMountSameImage(self):
        bd1 = mount_utils.BlockDevice("./test_data/image_lvm_whole_ext4.img")
        bd2 = mount_utils.BlockDevice("./test_data/image_lvm_whole_ext4.img")
        bd1.setup()
        bd1.mountroot = self.mountroot
        bd1.mount()
        try:
            bd2.setup()
            bd2.mountroot = self.mountroot
            bd2.mount()
            try:
                self.assertEqual(len(bd1.dm_devices), 1)
                self.assertEqual(len(bd2.dm_devices), 1)
                self.assertNotEqual(bd1.dm_devices, bd2.dm_devices)
                contents = []
                for folder in bd1.mountpoints + bd2.mountpoints:
                    self.assertFileExists(f"{folder}/testfile.txt")
                    self.assertFileIsReadOnly(f"{folder}/testfile.txt")
                    contents.append(Path(f"{folder}/testfile.txt").read_bytes())
                self.assertEqual(len(contents), 2)
                self.assertEqual(contents[0], contents[1])
            finally:
                bd2.umount()
        finally:
            bd1.umount()
        self.assertEqual(bd1.dm_devices, [])
        self.assertEqual(bd2.dm_devices, [])

    def test_MountNoPartitions(self):
        bd = mount_utils.BlockDevice("./test_data/image_without_partitions.img")
        bd.setup()
        bd.mountroot = self.mountroot
        bd.mount()

        for folder in bd.mountpoints:
            self.assertFileExists(f"{folder}/testfile.txt")
        bd.umount()

    @patch.object(mount_utils.BlockDevice, "_is_important_partition")
    def test_MountWithPartitions(self, mock_important):
        mock_important.return_value = True

        bd = mount_utils.BlockDevice("./test_data/image_with_partitions.img")
        bd.setup()
        bd.mountroot = self.mountroot
        bd.mount()

        for folder in bd.mountpoints:
            self.assertFileExists(f"{folder}/testfile.txt")

        bd.umount()

    @patch.object(mount_utils.BlockDevice, "_is_important_partition")
    @patch.object(mount_utils.BlockDevice, "_get_free_nbd_device")
    def test_MountWithQCOW2Partitions(self, mock_nbd, mock_important):
        mock_important.return_value = True
        mock_nbd.return_value = "/dev/nbd0"

        bd = mount_utils.BlockDevice("./test_data/image_with_partitions.qcow2")
        bd.setup()
        bd.mountroot = self.mountroot
        bd.mount()

        for folder in bd.mountpoints:
            self.assertFileExists(f"{folder}/testfile.txt")

        bd.umount()

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    @patch("openrelik_worker_common.mount_utils.pathlib.Path.exists")
    @patch.object(mount_utils.BlockDevice, "_get_free_nbd_device")
    def test_MountWithQCOW2Error(self, mock_nbd, mock_pathlib, mock_subprocess):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="not a qcow file", returncode=1
        )
        mock_pathlib.returnvalue = True
        mock_nbd.return_value = "/dev/nbd0"

        with self.assertRaises(RuntimeError) as e:
            mount_utils.BlockDevice("./test_data/nonexistent_qcow2_image.qcow2").setup()
        self.assertEqual(
            str(e.exception),
            "Error running qemu-nbd: None not a qcow file",
        )

    @patch.object(mount_utils.BlockDevice, "_parse_partitions")
    @patch.object(mount_utils.BlockDevice, "_blkinfo")
    @patch.object(mount_utils.BlockDevice, "_losetup")
    @patch.object(mount_utils.BlockDevice, "_required_modules_loaded")
    @patch.object(mount_utils.BlockDevice, "_required_tools_available")
    @patch.object(mount_utils.BlockDevice, "_ewfmount")
    @patch("openrelik_worker_common.mount_utils.pathlib.Path.exists")
    def test_EwfSetupUsesLoopDeviceWithoutNbdModuleCheck(
        self,
        mock_path_exists,
        mock_ewfmount,
        mock_tools,
        mock_modules,
        mock_losetup,
        mock_blkinfo,
        mock_parse_partitions,
    ):
        mock_path_exists.return_value = True
        mock_ewfmount.return_value = "/mnt/openrelik-ewf-test/ewf1"
        mock_losetup.return_value = "/dev/loop0"
        mock_blkinfo.return_value = {"blockdevices": []}
        mock_parse_partitions.return_value = []

        bd = mount_utils.BlockDevice(self.ewf_image_path)
        bd.setup()

        mock_ewfmount.assert_called_once_with()
        mock_modules.assert_not_called()
        mock_losetup.assert_called_once_with()
        self.assertEqual(bd.original_image_path, self.ewf_image_path)
        self.assertEqual(bd.image_path, "/mnt/openrelik-ewf-test/ewf1")
        self.assertEqual(bd.blkdevice, "/dev/loop0")

    @patch.object(mount_utils.BlockDevice, "_ewfumount")
    @patch.object(mount_utils.BlockDevice, "_losetup")
    @patch.object(mount_utils.BlockDevice, "_required_tools_available")
    @patch.object(mount_utils.BlockDevice, "_ewfmount")
    @patch("openrelik_worker_common.mount_utils.pathlib.Path.exists")
    def test_EwfSetupCleansUpEwfMountOnFailure(
        self,
        mock_path_exists,
        mock_ewfmount,
        mock_tools,
        mock_losetup,
        mock_ewfumount,
    ):
        mock_path_exists.return_value = True
        mock_losetup.side_effect = RuntimeError("losetup failed")

        bd = mount_utils.BlockDevice(self.ewf_image_path)

        def _ewfmount():
            bd.ewf_mount_path = "/mnt/openrelik-ewf-test"
            return "/mnt/openrelik-ewf-test/ewf1"

        mock_ewfmount.side_effect = _ewfmount

        with self.assertRaises(RuntimeError) as e:
            bd.setup()

        self.assertEqual(str(e.exception), "losetup failed")
        mock_ewfumount.assert_called_once_with()

    @patch.object(mount_utils.BlockDevice, "_ewfumount")
    @patch.object(mount_utils.BlockDevice, "_detach_device")
    @patch.object(mount_utils.BlockDevice, "_parse_partitions")
    @patch.object(mount_utils.BlockDevice, "_blkinfo")
    @patch.object(mount_utils.BlockDevice, "_losetup")
    @patch.object(mount_utils.BlockDevice, "_required_tools_available")
    @patch.object(mount_utils.BlockDevice, "_ewfmount")
    @patch("openrelik_worker_common.mount_utils.pathlib.Path.exists")
    def test_EwfSetupCleansUpBlockDeviceAndEwfMountOnFailure(
        self,
        mock_path_exists,
        mock_ewfmount,
        mock_tools,
        mock_losetup,
        mock_blkinfo,
        mock_parse_partitions,
        mock_detach_device,
        mock_ewfumount,
    ):
        mock_path_exists.return_value = True
        mock_losetup.return_value = "/dev/loop0"
        mock_blkinfo.side_effect = RuntimeError("lsblk failed")

        bd = mount_utils.BlockDevice(self.ewf_image_path)

        def _ewfmount():
            bd.ewf_mount_path = "/mnt/openrelik-ewf-test"
            return "/mnt/openrelik-ewf-test/ewf1"

        mock_ewfmount.side_effect = _ewfmount

        with self.assertRaises(RuntimeError) as e:
            bd.setup()

        self.assertEqual(str(e.exception), "lsblk failed")
        mock_detach_device.assert_called_once_with()
        mock_ewfumount.assert_called_once_with()
        mock_parse_partitions.assert_not_called()

    @patch.object(mount_utils.BlockDevice, "_ewfumount")
    @patch.object(mount_utils.BlockDevice, "_losetup")
    @patch.object(mount_utils.BlockDevice, "_required_tools_available")
    @patch.object(mount_utils.BlockDevice, "_ewfmount")
    @patch("openrelik_worker_common.mount_utils.pathlib.Path.exists")
    def test_EwfSetupReportsOriginalErrorWhenCleanupFails(
        self,
        mock_path_exists,
        mock_ewfmount,
        mock_tools,
        mock_losetup,
        mock_ewfumount,
    ):
        mock_path_exists.return_value = True
        mock_losetup.side_effect = RuntimeError("losetup failed")
        mock_ewfumount.side_effect = RuntimeError("cleanup failed")

        bd = mount_utils.BlockDevice(self.ewf_image_path)

        def _ewfmount():
            bd.ewf_mount_path = "/mnt/openrelik-ewf-test"
            return "/mnt/openrelik-ewf-test/ewf1"

        mock_ewfmount.side_effect = _ewfmount

        with (
            self.assertLogs("openrelik_worker_common.mount_utils", level="ERROR"),
            self.assertRaises(RuntimeError) as e,
        ):
            bd.setup()

        self.assertEqual(str(e.exception), "losetup failed")
        mock_ewfumount.assert_called_once_with()

    @patch("openrelik_worker_common.mount_utils.tempfile.mkdtemp")
    @patch("openrelik_worker_common.mount_utils.shutil.which")
    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    @patch("openrelik_worker_common.mount_utils.os.path.exists")
    def test_EwfMountUsesMountroot(
        self, mock_exists, mock_subprocess, mock_which, mock_mkdtemp
    ):
        mock_which.return_value = "/usr/bin/ewfmount"
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="", stderr="", returncode=0
        )
        mock_mkdtemp.return_value = "/custom-mnt/openrelik-ewf-test"
        mock_exists.return_value = True

        bd = mount_utils.BlockDevice(self.ewf_image_path)
        bd.mountroot = "/custom-mnt"
        raw_image_path = bd._ewfmount()

        mock_mkdtemp.assert_called_once_with(prefix="openrelik-ewf-", dir="/custom-mnt")
        self.assertEqual(raw_image_path, "/custom-mnt/openrelik-ewf-test/ewf1")

    @patch("openrelik_worker_common.mount_utils.shutil.rmtree")
    @patch("openrelik_worker_common.mount_utils.time.sleep")
    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    @patch("openrelik_worker_common.mount_utils.shutil.which")
    def test_EwfUmountKeepsMountPathOnFailure(
        self, mock_which, mock_subprocess, mock_sleep, mock_rmtree
    ):
        mock_which.return_value = "/usr/bin/tool"
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="", stderr="target is busy", returncode=1
        )

        bd = mount_utils.BlockDevice(self.ewf_image_path)
        bd.ewf_mount_path = "/mnt/openrelik-ewf-test"

        with self.assertRaises(RuntimeError) as e:
            bd._ewfumount()

        self.assertIn("Error unmounting EWF image mount", str(e.exception))
        self.assertEqual(bd.ewf_mount_path, "/mnt/openrelik-ewf-test")
        mock_sleep.assert_called_once_with(0.2)
        mock_rmtree.assert_not_called()

    @patch.object(mount_utils.BlockDevice, "_parse_partitions")
    @patch.object(mount_utils.BlockDevice, "_blkinfo")
    @patch.object(mount_utils.BlockDevice, "_nbdsetup")
    @patch.object(mount_utils.BlockDevice, "_required_modules_loaded")
    @patch.object(mount_utils.BlockDevice, "_required_tools_available")
    @patch("openrelik_worker_common.mount_utils.redis.Redis.from_url")
    @patch("openrelik_worker_common.mount_utils.pathlib.Path.exists")
    def test_QcowSetupChecksNbdModule(
        self,
        mock_path_exists,
        mock_redis,
        mock_tools,
        mock_modules,
        mock_nbdsetup,
        mock_blkinfo,
        mock_parse_partitions,
    ):
        mock_path_exists.return_value = True
        mock_nbdsetup.return_value = "/dev/nbd0"
        mock_blkinfo.return_value = {"blockdevices": []}
        mock_parse_partitions.return_value = []

        bd = mount_utils.BlockDevice("./test_data/image_with_partitions.qcow2")
        bd.setup()

        mock_modules.assert_called_once_with()
        mock_nbdsetup.assert_called_once_with()
        self.assertEqual(bd.blkdevice, "/dev/nbd0")

    @patch.object(mount_utils.BlockDevice, "_ewfumount")
    @patch.object(mount_utils.BlockDevice, "_detach_device")
    @patch.object(mount_utils.BlockDevice, "_umount_all")
    def test_UmountCleansUpEwfMount(
        self, mock_umount_all, mock_detach_device, mock_ewfumount
    ):
        bd = mount_utils.BlockDevice(self.ewf_image_path)
        bd.blkdevice = "/dev/loop0"
        bd.ewf_mount_path = "/mnt/openrelik-ewf-test"

        bd.umount()

        mock_umount_all.assert_called_once_with()
        mock_detach_device.assert_called_once_with()
        mock_ewfumount.assert_called_once_with()

    @patch.object(mount_utils.BlockDevice, "_is_important_partition")
    def test_MountWithNonExistingPartition(self, mock_important):
        mock_important.return_value = True

        bd = mount_utils.BlockDevice("./test_data/image_with_partitions.img")
        bd.setup()
        bd.mountroot = self.mountroot

        missing_partition = f"{bd.blkdevice}p999"
        with self.assertRaises(RuntimeError) as e:
            bd.mount(partition_name=missing_partition)
        self.assertEqual(
            str(e.exception),
            f"Error running mount: partition name {missing_partition} not found",
        )

        bd.umount()

    @patch.object(mount_utils.BlockDevice, "_is_important_partition")
    def test_MountWithNamedPartition(self, mock_important):
        mock_important.return_value = True

        bd = mount_utils.BlockDevice("./test_data/image_with_partitions.img")
        bd.setup()
        bd.mountroot = self.mountroot
        bd.mount(partition_name=bd.partitions[0])

        for folder in bd.mountpoints:
            self.assertFileExists(f"{folder}/testfile.txt")

        bd.umount()

    def test_MountNothingTodo(self):
        bd = mount_utils.BlockDevice("./test_data/image_with_partitions.img")
        bd.setup()

        bd.blkdevice = "/dev/doesnotexist"
        bd.partitions = ""

        with self.assertRaises(RuntimeError) as e:
            bd.mount()
        self.assertEqual(
            str(e.exception),
            "Error running blkid on /dev/doesnotexist:  ",
        )

    @patch.object(mount_utils.BlockDevice, "_is_important_partition")
    def test_ParsePartitionsEmpty(self, mock_important):
        mock_important.return_value = True

        bd = mount_utils.BlockDevice("./test_data/image_vfat.img")
        bd.setup()
        self.assertEqual(bd.partitions, [])

    @patch.object(mount_utils.BlockDevice, "_is_important_partition")
    def test_ParsePartitions(self, mock_important):
        mock_important.return_value = True

        bd = mount_utils.BlockDevice("./test_data/image_with_partitions.img")
        bd.setup()
        self.assertEqual(
            bd.partitions,
            [f"{bd.blkdevice}p1", f"{bd.blkdevice}p2"],
        )

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_DetachDevice(self, mock_subprocess):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="Device does not exist", stderr="", returncode=1
        )
        bd = mount_utils.BlockDevice("./test_data/image_vfat.img")
        bd.blkdevice = "/dev/nbd0"
        with self.assertRaises(RuntimeError) as e:
            bd._detach_device()
        self.assertEqual(
            str(e.exception),
            "Error detaching block device:  Device does not exist",
        )

    def test_Umount(self):
        bd = mount_utils.BlockDevice("./test_data/image_vfat.img")
        bd.setup()
        bd.mountroot = self.mountroot
        bd.mount()
        mountpoints = bd.mountpoints.copy()
        bd.umount()

        self.assertEqual(bd.mountpoints, [])
        for folder in mountpoints:
            self.assertFileDoesNotExists(folder)

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_UmountFail(self, mock_subprocess):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="", stderr="umount failed.", returncode=1
        )
        bd = mount_utils.BlockDevice("./test_data/image_vfat.img")
        bd.mountpoints = ["/mnt/folder"]

        with self.assertRaises(RuntimeError) as e:
            bd._umount_all()
        self.assertEqual(
            str(e.exception),
            "Error running umount on /mnt/folder: umount failed. ",
        )

    @patch.object(mount_utils.BlockDevice, "_get_fstype")
    def test_IsImportantPartition(self, mock_fstype):
        bd = mount_utils.BlockDevice("./test_data/image_vfat.img")
        bd.setup()
        partition = {"name": "loop0p1", "size": 1000000000}

        mock_fstype.return_value = "ext4"
        self.assertTrue(bd._is_important_partition(partition))

        mock_fstype.return_value = "typenotsupported"
        self.assertFalse(bd._is_important_partition(partition))

    @patch("openrelik_worker_common.mount_utils.shutil.which")
    def test_RequiredToolsAvailable_all_tools_available(self, mock_which):
        mock_which.return_value = "/path/to/tool"
        result = mount_utils.BlockDevice._required_tools_available(None)
        self.assertTrue(result)

    @patch("openrelik_worker_common.mount_utils.shutil.which")
    def test_RequiredToolsAvailable_no_tools_available(self, mock_which):
        mock_which.return_value = None
        with self.assertRaises(
            RuntimeError,
        ) as e:
            mount_utils.BlockDevice._required_tools_available(None)
        self.assertEqual(
            str(e.exception),
            "Missing required tools: lsblk blkid blockdev mount qemu-nbd sudo fdisk ntfsinfo. Make sure you have the fdisk, qemu-utils and ntfs-3g packages installed!",
        )

    @patch("openrelik_worker_common.mount_utils.shutil.which")
    def test_RequiredToolsAvailable__some_tools_available(self, mock_which):
        mock_which.side_effect = [
            "/path/to/lsblk",
            None,
            "/path/to/blockdev",
            "/path/to/mount",
            None,
            None,
            "/path/to/partprobe",
            "/path/to/ntfsinfo",
        ]
        with self.assertRaises(
            RuntimeError,
        ) as e:
            mount_utils.BlockDevice._required_tools_available(None)
        self.assertEqual(
            str(e.exception),
            "Missing required tools: blkid qemu-nbd sudo. Make sure you have the fdisk, qemu-utils and ntfs-3g packages installed!",
        )

    @staticmethod
    def _pvs_row(
        name="/dev/loop0",
        pe_start=1048576,
        vg_uuid="vg-uuid",
        vg_name="openrelik-vg",
    ):
        return {
            "pv_name": name,
            "pv_uuid": "pv-uuid",
            "vg_name": vg_name,
            "vg_uuid": vg_uuid,
            "pe_start": str(pe_start),
            "pv_size": str(1024 * 1024 * 1024),
        }

    @staticmethod
    def _lvs_row(
        name="openrelik-lv1",
        lv_uuid="lv-uuid",
        vg_uuid="vg-uuid",
        lv_size=8388608,
        extent_size=4194304,
        segtype="linear",
        seg_start=0,
        seg_size=8388608,
        pe_ranges="/dev/loop0:0-1",
        stripe_size=0,
    ):
        return {
            "lv_name": name,
            "lv_uuid": lv_uuid,
            "vg_name": "openrelik-vg",
            "vg_uuid": vg_uuid,
            "lv_size": str(lv_size),
            "vg_extent_size": str(extent_size),
            "segtype": segtype,
            "seg_start": str(seg_start),
            "seg_size": str(seg_size),
            "seg_pe_ranges": pe_ranges,
            "stripe_size": str(stripe_size),
        }

    @patch.object(mount_utils.BlockDevice, "_get_fstype")
    def test_IsLvm2Member(self, mock_fstype):
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        mock_fstype.return_value = "LVM2_member"
        self.assertTrue(bd._is_lvm2_member("/dev/loop0"))

        mock_fstype.return_value = "ext4"
        self.assertFalse(bd._is_lvm2_member("/dev/loop0"))

    @patch("openrelik_worker_common.mount_utils.shutil.which")
    def test_RequiredLvmToolsAvailable_all_tools_available(self, mock_which):
        mock_which.return_value = "/path/to/tool"
        result = mount_utils.BlockDevice._required_lvm_tools_available(None)
        self.assertTrue(result)

    @patch("openrelik_worker_common.mount_utils.shutil.which")
    def test_RequiredLvmToolsAvailable_missing_tools(self, mock_which):
        mock_which.side_effect = ["/path/to/pvs", None, "/path/to/dmsetup"]
        with self.assertRaises(RuntimeError) as e:
            mount_utils.BlockDevice._required_lvm_tools_available(None)
        self.assertEqual(
            str(e.exception),
            "Missing required LVM tools: lvs. Make sure the lvm2 package is installed!",
        )

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_LvmReport(self, mock_subprocess):
        payload = {"report": [{"pv": [self._pvs_row()]}], "log": []}
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout=json.dumps(payload), stderr="", returncode=0
        )
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        self.assertEqual(
            bd._lvm_report("pvs", ["pv_name", "pe_start"], ["/dev/loop0"]),
            [self._pvs_row()],
        )
        mock_subprocess.assert_called_once_with(
            [
                "sudo",
                "pvs",
                "--noheadings",
                "--units",
                "b",
                "--nosuffix",
                "--reportformat",
                "json",
                "--nohints",
                "--devices",
                "/dev/loop0",
                "-o",
                "pv_name,pe_start",
            ],
            capture_output=True,
            check=False,
            text=True,
        )

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_LvmReportError(self, mock_subprocess):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="", stderr="device not found", returncode=1
        )
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        with self.assertRaises(RuntimeError) as e:
            bd._lvm_report("pvs", ["pv_name"], ["/dev/loop0"])
        self.assertIn("Error running pvs on /dev/loop0", str(e.exception))

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_LvmReportInvalidJson(self, mock_subprocess):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="not json", stderr="", returncode=0
        )
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        with self.assertRaises(RuntimeError) as e:
            bd._lvm_report("pvs", ["pv_name"], ["/dev/loop0"])
        self.assertIn("Error parsing pvs JSON output", str(e.exception))

    def test_ParsePeRanges(self):
        self.assertEqual(
            mount_utils.BlockDevice._parse_pe_ranges(
                "/dev/loop0p1:0-10,/dev/loop0p2:20-30"
            ),
            [("/dev/loop0p1", 0, 10), ("/dev/loop0p2", 20, 30)],
        )

    @patch("openrelik_worker_common.mount_utils.os.path.exists")
    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_GetFsTypeNoFilesystem(self, mock_subprocess, mock_exists):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="", stderr="", returncode=2
        )
        mock_exists.return_value = True
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        with self.assertRaises(mount_utils.NoFilesystemError) as e:
            bd._get_fstype("/dev/mapper/openrelik-test-1")
        self.assertEqual(
            str(e.exception),
            "No filesystem found on /dev/mapper/openrelik-test-1",
        )

    @patch("openrelik_worker_common.mount_utils.os.path.exists")
    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_GetFsTypeMissingDeviceIsNotNoFilesystemError(
        self, mock_subprocess, mock_exists
    ):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="", stderr="", returncode=2
        )
        mock_exists.return_value = False
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        with self.assertRaises(RuntimeError) as e:
            bd._get_fstype("/dev/mapper/openrelik-missing")
        self.assertNotIsInstance(e.exception, mount_utils.NoFilesystemError)
        self.assertEqual(
            str(e.exception),
            "Error running blkid on /dev/mapper/openrelik-missing:  ",
        )

    def test_BuildLvmTableLinear(self):
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        lv = self._lvs_row()

        self.assertEqual(
            bd._build_lvm_table(lv, [lv], {"/dev/loop0": self._pvs_row()}),
            "0 16384 linear /dev/loop0 2048",
        )

    def test_BuildLvmTableMultiSegment(self):
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        lv = self._lvs_row()
        segments = [
            self._lvs_row(seg_start=0, seg_size=4194304, pe_ranges="/dev/loop0:0-0"),
            self._lvs_row(
                seg_start=4194304, seg_size=4194304, pe_ranges="/dev/loop0:1-1"
            ),
        ]

        self.assertEqual(
            bd._build_lvm_table(lv, segments, {"/dev/loop0": self._pvs_row()}),
            "0 8192 linear /dev/loop0 2048\n"
            "8192 8192 linear /dev/loop0 10240",
        )

    def test_BuildLvmTableStriped(self):
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        lv = self._lvs_row(segtype="striped")
        segment = self._lvs_row(
            segtype="striped",
            pe_ranges="/dev/loop0p1:0-0,/dev/loop0p2:0-0",
            stripe_size=4194304,
        )
        pv_info = {
            "/dev/loop0p1": self._pvs_row(name="/dev/loop0p1"),
            "/dev/loop0p2": self._pvs_row(name="/dev/loop0p2"),
        }

        self.assertEqual(
            bd._build_lvm_table(lv, [segment], pv_info),
            "0 16384 striped 2 8192 /dev/loop0p1 2048 /dev/loop0p2 2048",
        )

    def test_BuildLvmTableSkipsUnsupportedSegtype(self):
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        segment = self._lvs_row(segtype="thin")

        with self.assertLogs(
            "openrelik_worker_common.mount_utils", level="WARNING"
        ) as cm:
            self.assertIsNone(
                bd._build_lvm_table(
                    segment, [segment], {"/dev/loop0": self._pvs_row()}
                )
            )
        self.assertIn("segment type thin is not supported", cm.output[0])

    def test_BuildLvmTableSkipsMissingPv(self):
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        segment = self._lvs_row(pe_ranges="/dev/loop9:0-1")

        self.assertIsNone(
            bd._build_lvm_table(segment, [segment], {"/dev/loop0": self._pvs_row()})
        )

    def test_BuildLvmTableSkipsNonContiguous(self):
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        lv = self._lvs_row(lv_size=12582912)
        segments = [
            self._lvs_row(seg_start=0, seg_size=4194304, pe_ranges="/dev/loop0:0-0"),
            self._lvs_row(
                seg_start=8388608, seg_size=4194304, pe_ranges="/dev/loop0:2-2"
            ),
        ]

        self.assertIsNone(
            bd._build_lvm_table(lv, segments, {"/dev/loop0": self._pvs_row()})
        )

    def test_BuildLvmTableSkipsExtentMismatch(self):
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        segment = self._lvs_row(
            seg_size=4194304, pe_ranges="/dev/loop0:0-1"
        )

        self.assertIsNone(
            bd._build_lvm_table(
                segment, [segment], {"/dev/loop0": self._pvs_row()}
            )
        )

    def test_BuildLvmTableSkipsShortCoverage(self):
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        lv = self._lvs_row(lv_size=12582912)
        segment = self._lvs_row()

        self.assertIsNone(
            bd._build_lvm_table(lv, [segment], {"/dev/loop0": self._pvs_row()})
        )

    @patch.object(mount_utils.BlockDevice, "_get_dm_fstype")
    @patch.object(mount_utils.BlockDevice, "_wait_for_dm_device")
    @patch.object(mount_utils.BlockDevice, "_create_dm_device")
    @patch.object(mount_utils.BlockDevice, "_build_lvm_table")
    @patch.object(mount_utils.BlockDevice, "_lvm_report")
    @patch.object(mount_utils.BlockDevice, "_required_lvm_tools_available")
    def test_GetLvmMountTargets(
        self,
        mock_lvm_tools,
        mock_report,
        mock_build_table,
        mock_create_dm,
        mock_wait_for_dm,
        mock_get_dm_fstype,
    ):
        mock_report.side_effect = [[self._pvs_row()], [self._lvs_row()]]
        mock_build_table.return_value = "0 16384 linear /dev/loop0 2048"
        mock_get_dm_fstype.return_value = "ext4"
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        targets = bd._get_lvm_mount_targets(["/dev/loop0"])

        self.assertEqual(len(targets), 1)
        self.assertTrue(targets[0].startswith("/dev/mapper/openrelik-"))
        mock_create_dm.assert_called_once_with(
            targets[0].rsplit("/", 1)[-1],
            "0 16384 linear /dev/loop0 2048",
        )
        mock_wait_for_dm.assert_called_once_with(targets[0], 8388608)
        mock_lvm_tools.assert_called_once_with()

    @patch.object(mount_utils.BlockDevice, "_remove_dm_device")
    @patch.object(mount_utils.BlockDevice, "_get_dm_fstype")
    @patch.object(mount_utils.BlockDevice, "_wait_for_dm_device")
    @patch.object(mount_utils.BlockDevice, "_create_dm_device")
    @patch.object(mount_utils.BlockDevice, "_build_lvm_table")
    @patch.object(mount_utils.BlockDevice, "_lvm_report")
    @patch.object(mount_utils.BlockDevice, "_required_lvm_tools_available")
    def test_GetLvmMountTargetsIgnoresUnformattedLogicalVolume(
        self,
        mock_lvm_tools,
        mock_report,
        mock_build_table,
        mock_create_dm,
        mock_wait_for_dm,
        mock_get_dm_fstype,
        mock_remove_dm,
    ):
        mock_report.side_effect = [
            [self._pvs_row()],
            [
                self._lvs_row(name="openrelik-lv1", lv_uuid="lv-uuid-1"),
                self._lvs_row(name="openrelik-lv2", lv_uuid="lv-uuid-2"),
            ],
        ]
        mock_build_table.return_value = "0 16384 linear /dev/loop0 2048"

        def fstype(path):
            if path.endswith("-1"):
                raise mount_utils.NoFilesystemError("No filesystem found")
            return "ext4"

        mock_get_dm_fstype.side_effect = fstype
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        with self.assertLogs(
            "openrelik_worker_common.mount_utils", level="WARNING"
        ) as cm:
            targets = bd._get_lvm_mount_targets(["/dev/loop0"])

        self.assertEqual(len(targets), 1)
        self.assertTrue(targets[0].endswith("-2"))
        mock_remove_dm.assert_called_once()
        self.assertTrue(mock_remove_dm.call_args.args[0].endswith("-1"))
        self.assertIn("No filesystem found", cm.output[0])

    @patch.object(mount_utils.BlockDevice, "_remove_dm_devices")
    @patch.object(mount_utils.BlockDevice, "_get_dm_fstype")
    @patch.object(mount_utils.BlockDevice, "_wait_for_dm_device")
    @patch.object(mount_utils.BlockDevice, "_create_dm_device")
    @patch.object(mount_utils.BlockDevice, "_build_lvm_table")
    @patch.object(mount_utils.BlockDevice, "_lvm_report")
    @patch.object(mount_utils.BlockDevice, "_required_lvm_tools_available")
    def test_GetLvmMountTargetsPropagatesUnexpectedErrors(
        self,
        mock_lvm_tools,
        mock_report,
        mock_build_table,
        mock_create_dm,
        mock_wait_for_dm,
        mock_get_dm_fstype,
        mock_remove_dm_devices,
    ):
        mock_report.side_effect = [[self._pvs_row()], [self._lvs_row()]]
        mock_build_table.return_value = "0 16384 linear /dev/loop0 2048"
        mock_get_dm_fstype.side_effect = RuntimeError("blkid pointer failure")
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        with self.assertRaises(RuntimeError) as e:
            bd._get_lvm_mount_targets(["/dev/loop0"])
        self.assertEqual(str(e.exception), "blkid pointer failure")
        mock_remove_dm_devices.assert_called_once_with()

    @patch.object(mount_utils.BlockDevice, "_remove_dm_device")
    @patch.object(mount_utils.BlockDevice, "_get_dm_fstype")
    @patch.object(mount_utils.BlockDevice, "_wait_for_dm_device")
    @patch.object(mount_utils.BlockDevice, "_create_dm_device")
    @patch.object(mount_utils.BlockDevice, "_build_lvm_table")
    @patch.object(mount_utils.BlockDevice, "_lvm_report")
    @patch.object(mount_utils.BlockDevice, "_required_lvm_tools_available")
    def test_GetLvmMountTargetsSkipsUnsupportedFilesystem(
        self,
        mock_lvm_tools,
        mock_report,
        mock_build_table,
        mock_create_dm,
        mock_wait_for_dm,
        mock_get_dm_fstype,
        mock_remove_dm,
    ):
        mock_report.side_effect = [[self._pvs_row()], [self._lvs_row()]]
        mock_build_table.return_value = "0 16384 linear /dev/loop0 2048"
        mock_get_dm_fstype.return_value = "swap"
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        with self.assertLogs(
            "openrelik_worker_common.mount_utils", level="WARNING"
        ) as cm:
            self.assertEqual(bd._get_lvm_mount_targets(["/dev/loop0"]), [])

        mock_remove_dm.assert_called_once()
        self.assertIn("not supported", cm.output[0])

    @patch.object(mount_utils.BlockDevice, "_lvm_report")
    @patch.object(mount_utils.BlockDevice, "_required_lvm_tools_available")
    def test_GetLvmMountTargetsNoMetadata(self, mock_lvm_tools, mock_report):
        mock_report.return_value = []
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        self.assertEqual(bd._get_lvm_mount_targets(["/dev/loop0"]), [])

    def test_NewDmName(self):
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        first = bd._new_dm_name()
        second = bd._new_dm_name()

        self.assertTrue(first.startswith("openrelik-"))
        self.assertNotEqual(first, second)
        self.assertTrue(second.endswith("-2"))

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_WaitForDmDeviceReady(self, mock_subprocess):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="8388608\n", stderr="", returncode=0
        )
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        bd._wait_for_dm_device("/dev/mapper/openrelik-test-1", 8388608)

        mock_subprocess.assert_called_once_with(
            ["sudo", "blockdev", "--getsize64", "/dev/mapper/openrelik-test-1"],
            capture_output=True,
            check=False,
            text=True,
        )

    @patch("openrelik_worker_common.mount_utils.time.sleep")
    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_WaitForDmDeviceRetries(self, mock_subprocess, mock_sleep):
        mock_subprocess.side_effect = [
            subprocess.CompletedProcess(
                args=[], stdout="0\n", stderr="", returncode=0
            ),
            subprocess.CompletedProcess(
                args=[], stdout="8388608\n", stderr="", returncode=0
            ),
        ]
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        bd._wait_for_dm_device("/dev/mapper/openrelik-test-1", 8388608)

        mock_sleep.assert_called_once_with(bd.DM_READY_POLL_SECONDS)

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_WaitForDmDeviceTimeout(self, mock_subprocess):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="0\n", stderr="", returncode=0
        )
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        bd.DM_READY_TIMEOUT_SECONDS = 0

        with self.assertRaises(RuntimeError) as e:
            bd._wait_for_dm_device("/dev/mapper/openrelik-test-1", 8388608)
        self.assertIn("did not become ready", str(e.exception))

    @patch("openrelik_worker_common.mount_utils.time.sleep")
    @patch.object(mount_utils.BlockDevice, "_get_fstype")
    def test_GetDmFstypeRetries(self, mock_get_fstype, mock_sleep):
        mock_get_fstype.side_effect = [
            mount_utils.NoFilesystemError("No filesystem found"),
            "ext4",
        ]
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        self.assertEqual(
            bd._get_dm_fstype("/dev/mapper/openrelik-test-1"), "ext4"
        )
        mock_sleep.assert_called_once_with(bd.DM_FSTYPE_RETRY_SECONDS)

    @patch("openrelik_worker_common.mount_utils.time.sleep")
    @patch.object(mount_utils.BlockDevice, "_get_fstype")
    def test_GetDmFstypeRetriesRuntimeError(self, mock_get_fstype, mock_sleep):
        mock_get_fstype.side_effect = [
            RuntimeError("blkid failed"),
            "ext4",
        ]
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        self.assertEqual(
            bd._get_dm_fstype("/dev/mapper/openrelik-test-1"), "ext4"
        )
        mock_sleep.assert_called_once_with(bd.DM_FSTYPE_RETRY_SECONDS)

    @patch("openrelik_worker_common.mount_utils.time.sleep")
    @patch.object(mount_utils.BlockDevice, "_get_fstype")
    def test_GetDmFstypeRaisesAfterAttempts(self, mock_get_fstype, mock_sleep):
        mock_get_fstype.side_effect = mount_utils.NoFilesystemError(
            "No filesystem found"
        )
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        with self.assertRaises(mount_utils.NoFilesystemError):
            bd._get_dm_fstype("/dev/mapper/openrelik-test-1")
        self.assertEqual(mock_get_fstype.call_count, bd.DM_FSTYPE_ATTEMPTS)

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_CreateDmDevice(self, mock_subprocess):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="", stderr="", returncode=0
        )
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        bd._create_dm_device("openrelik-test-1", "0 16384 linear /dev/loop0 2048")

        self.assertEqual(bd.dm_devices, ["openrelik-test-1"])
        mock_subprocess.assert_called_once_with(
            [
                "sudo",
                "dmsetup",
                "create",
                "--readonly",
                "--addnodeoncreate",
                "openrelik-test-1",
                "--table",
                "0 16384 linear /dev/loop0 2048",
            ],
            capture_output=True,
            check=False,
            text=True,
        )

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_CreateDmDeviceError(self, mock_subprocess):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="", stderr="device busy", returncode=1
        )
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")

        with self.assertRaises(RuntimeError) as e:
            bd._create_dm_device(
                "openrelik-test-1", "0 16384 linear /dev/loop0 2048"
            )
        self.assertIn("Error creating device-mapper device", str(e.exception))
        self.assertEqual(bd.dm_devices, [])

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_RemoveDmDevices(self, mock_subprocess):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="", stderr="", returncode=0
        )
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        bd.dm_devices = ["openrelik-test-1", "openrelik-test-2"]

        bd._remove_dm_devices()

        self.assertEqual(bd.dm_devices, [])
        removed = [call.args[0][-1] for call in mock_subprocess.call_args_list]
        self.assertEqual(removed, ["openrelik-test-2", "openrelik-test-1"])

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_RemoveDmDevicesError(self, mock_subprocess):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="", stderr="device busy", returncode=1
        )
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        bd.dm_devices = ["openrelik-test-1"]

        with self.assertRaises(RuntimeError) as e:
            bd._remove_dm_devices()
        self.assertIn(
            "Error removing device-mapper device openrelik-test-1",
            str(e.exception),
        )
        self.assertEqual(bd.dm_devices, ["openrelik-test-1"])

    @patch.object(mount_utils.BlockDevice, "_is_lvm2_member")
    def test_GetLvmDevicesWholeDisk(self, mock_is_lvm2_member):
        mock_is_lvm2_member.return_value = True
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img")
        bd.blkdevice = "/dev/loop0"
        bd.blkdeviceinfo = {"blockdevices": [{"name": "loop0"}]}

        self.assertEqual(bd._get_lvm_devices(), ["/dev/loop0"])
        mock_is_lvm2_member.assert_called_once_with("/dev/loop0")

    @patch.object(mount_utils.BlockDevice, "_is_lvm2_member")
    def test_GetLvmDevicesPartitions(self, mock_is_lvm2_member):
        mock_is_lvm2_member.side_effect = [True, False]
        bd = mount_utils.BlockDevice("./test_data/image_lvm2.img", min_partition_size=1)
        bd.blkdevice = "/dev/loop0"
        bd.blkdeviceinfo = {
            "blockdevices": [
                {
                    "name": "loop0",
                    "children": [
                        {"name": "loop0p1", "size": 1024},
                        {"name": "loop0p2", "size": 1024},
                    ],
                }
            ]
        }

        self.assertEqual(bd._get_lvm_devices(), ["/dev/loop0p1"])

    @patch.object(mount_utils.BlockDevice, "_is_important_partition")
    @patch.object(mount_utils.BlockDevice, "_is_lvm2_member")
    def test_ParsePartitionsSkipsLvmProbeForSmallPartitions(
        self, mock_lvm2_member, mock_important
    ):
        mock_lvm2_member.return_value = False
        mock_important.return_value = False
        bd = mount_utils.BlockDevice("./test_data/image_vfat.img")
        bd.blkdevice = "/dev/loop0"
        bd.blkdeviceinfo = {
            "blockdevices": [
                {
                    "name": "loop0",
                    "children": [
                        {"name": "loop0p1", "size": 1048576},
                        {"name": "loop0p2", "size": bd.min_partition_size},
                    ],
                }
            ]
        }

        self.assertEqual(bd._parse_partitions(), [])
        mock_lvm2_member.assert_called_once_with("/dev/loop0p2")
        self.assertEqual(mock_important.call_count, 2)

    @patch.object(mount_utils.BlockDevice, "_detach_device")
    @patch.object(mount_utils.BlockDevice, "_remove_dm_devices")
    @patch.object(mount_utils.BlockDevice, "_parse_partitions")
    @patch.object(mount_utils.BlockDevice, "_blkinfo")
    @patch.object(mount_utils.BlockDevice, "_losetup")
    @patch.object(mount_utils.BlockDevice, "_required_tools_available")
    @patch("openrelik_worker_common.mount_utils.pathlib.Path.exists")
    def test_SetupFailureRemovesDmDevices(
        self,
        mock_exists,
        mock_tools,
        mock_losetup,
        mock_blkinfo,
        mock_parse,
        mock_remove_dm,
        mock_detach,
    ):
        mock_exists.return_value = True
        mock_losetup.return_value = "/dev/loop0"
        mock_blkinfo.return_value = {"blockdevices": []}
        mock_parse.side_effect = RuntimeError("parse failed")
        bd = mount_utils.BlockDevice("./test_data/image_lvm_whole_ext4.img")

        with self.assertRaises(RuntimeError) as e:
            bd.setup()

        self.assertEqual(str(e.exception), "parse failed")
        mock_remove_dm.assert_called_once_with()
        mock_detach.assert_called_once_with()

    def test_GetMountPath_default(self):
        bd = mount_utils.BlockDevice(
            "./test_data/image_vfat.img", max_mountpath_size=10
        )
        bd.mountroot = "/mnt"  # length = 4
        mountpath = bd._get_mount_path()

        self.assertEqual(len(mountpath), 10)  # path == "/mnt/{uuid}", length == 10

    def test_GetMountPath_max(self):
        bd = mount_utils.BlockDevice("./test_data/image_vfat.img")
        bd.mountroot = "/mnt"  # length = 4
        mountpath = bd._get_mount_path()

        self.assertEqual(len(mountpath), 37)  # path == "/mnt/{uuid}", length == 37

    def test_GetMountPath_error(self):
        bd = mount_utils.BlockDevice("./test_data/image_vfat.img", max_mountpath_size=5)
        bd.mountroot = "/mnt"  # length = 4

        with self.assertRaises(
            RuntimeError,
        ) as e:
            bd._get_mount_path()
        self.assertEqual(
            str(e.exception),
            "Error generating mount path: the max_mount_path size (5) is too short, please choose a larger maximum mountpath size, minimum is self.mountroot + 1",
        )

    @patch("openrelik_worker_common.mount_utils.subprocess.run")
    def test_IsImportantPartitionNone(self, mock_subprocess):
        mock_subprocess.return_value = subprocess.CompletedProcess(
            args=[], stdout="", stderr="", returncode=0
        )
        bd = mount_utils.BlockDevice("./test_data/image_vfat.img")
        partition = {"name": "test_partition_name", "size": 1000000000}
        with self.assertLogs(
            "openrelik_worker_common.mount_utils", level="WARNING"
        ) as cm:
            bd._is_important_partition(partition)
            self.assertEqual(
                cm.output,
                [
                    "WARNING:openrelik_worker_common.mount_utils:Ignoring partition /dev/test_partition_name as fs type not available!"
                ],
            )

    def tearDown(self):
        # Cleanup any left over loop/nbd devices
        losetup_command = ["sudo", "losetup", "-D"]
        subprocess.run(losetup_command, capture_output=False, check=False)
        for dnr in range(11):
            nbd_command = ["sudo", "qemu-nbd", "-d", f"/dev/nbd{dnr}"]
            subprocess.run(
                nbd_command,
                capture_output=False,
                check=False,
                stdout=subprocess.DEVNULL,
            )

    @classmethod
    def tearDownClass(self):
        pass


class TestBlockDeviceRedisLock(unittest.TestCase):
    """Unit tests for QCOW2 NBD Redis lock renewal and safe idempotent release."""

    @contextlib.contextmanager
    def _patch_qcow2_setup(
        self,
        bd: mount_utils.BlockDevice,
        fake_redis: FakeStrictRedis,
        *,
        hostname: str = "test_host",
        subprocess_side_effect=None,
        blkinfo_side_effect=None,
    ):
        subprocess_kwargs = (
            {"side_effect": subprocess_side_effect}
            if subprocess_side_effect is not None
            else {
                "return_value": subprocess.CompletedProcess(
                    args=[], stdout="", stderr="", returncode=0
                )
            }
        )
        blkinfo_kwargs = (
            {"side_effect": blkinfo_side_effect}
            if blkinfo_side_effect is not None
            else {"return_value": {"blockdevices": []}}
        )
        with (
            patch(
                "openrelik_worker_common.mount_utils.pathlib.Path.exists",
                return_value=True,
            ),
            patch.object(bd, "_required_tools_available", return_value=True),
            patch.object(bd, "_required_modules_loaded"),
            patch(
                "openrelik_worker_common.mount_utils.redis.Redis.from_url",
                return_value=fake_redis,
            ),
            patch.object(bd, "_get_hostname", return_value=hostname),
            patch("openrelik_worker_common.mount_utils.time.sleep"),
            patch(
                "openrelik_worker_common.mount_utils.subprocess.run",
                **subprocess_kwargs,
            ),
            patch.object(bd, "_blkinfo", **blkinfo_kwargs),
            patch.object(bd, "_parse_partitions", return_value=[]),
        ):
            yield

    def _setup_qcow2_block_device(
        self, fake_redis: FakeStrictRedis, hostname: str = "test_host"
    ) -> mount_utils.BlockDevice:
        bd = mount_utils.BlockDevice("/mock/disk.qcow2")
        with self._patch_qcow2_setup(bd, fake_redis, hostname=hostname):
            bd.setup()
        return bd

    def test_UmountIdempotentOnQcow2(self):
        fake_redis = FakeStrictRedis(server_type="redis")
        bd = self._setup_qcow2_block_device(fake_redis)
        self.assertIsNotNone(fake_redis.get("test_host-/dev/nbd0"))

        with patch(
            "openrelik_worker_common.mount_utils.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], stdout="", stderr="", returncode=0
            ),
        ):
            bd.umount()
            self.assertIsNone(fake_redis.get("test_host-/dev/nbd0"))
            self.assertIsNone(bd.redis_lock)
            # Second umount() call must be a safe no-op without LockNotOwnedError.
            bd.umount()

    def test_UmountWhenRedisLockAlreadyExpired(self):
        fake_redis = FakeStrictRedis(server_type="redis")
        bd = self._setup_qcow2_block_device(fake_redis)
        # Simulate the Redis lock key expiring before umount() runs.
        fake_redis.delete("test_host-/dev/nbd0")

        with patch(
            "openrelik_worker_common.mount_utils.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], stdout="", stderr="", returncode=0
            ),
        ):
            with self.assertLogs(
                "openrelik_worker_common.mount_utils", level="WARNING"
            ) as cm:
                bd.umount()

        self.assertTrue(
            any("Could not release Redis lock" in entry for entry in cm.output)
        )
        self.assertFalse(any(entry.startswith("ERROR:") for entry in cm.output))
        self.assertIsNone(bd.redis_lock)

    def test_LockRenewalExtendsTtlAndStopsOnUmount(self):
        fake_redis = FakeStrictRedis(server_type="redis")
        with (
            patch.object(mount_utils.BlockDevice, "LOCK_TIMEOUT_SECONDS", 30),
            patch.object(mount_utils.BlockDevice, "LOCK_RENEW_INTERVAL_SECONDS", 0.05),
        ):
            bd = self._setup_qcow2_block_device(fake_redis)
            try:
                renew_thread = bd._lock_renew_thread
                self.assertIsNotNone(renew_thread)
                self.assertTrue(renew_thread.is_alive())

                # Drop TTL to 1 second and verify background renewal restores it.
                self.assertTrue(fake_redis.pexpire("test_host-/dev/nbd0", 1000))

                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline:
                    if fake_redis.pttl("test_host-/dev/nbd0") > 5000:
                        break
                    time.sleep(0.02)

                self.assertGreater(fake_redis.pttl("test_host-/dev/nbd0"), 5000)

                with patch(
                    "openrelik_worker_common.mount_utils.subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        args=[], stdout="", stderr="", returncode=0
                    ),
                ):
                    bd.umount()

                self.assertFalse(renew_thread.is_alive())
                self.assertIsNone(bd._lock_renew_thread)
                self.assertIsNone(bd.redis_lock)
                self.assertIsNone(fake_redis.get("test_host-/dev/nbd0"))
            finally:
                bd._release_redis_lock()

    def test_SetupFailureStopsRenewalAndReleasesRedisLock(self):
        fake_redis = FakeStrictRedis(server_type="redis")
        bd = mount_utils.BlockDevice("/mock/disk.qcow2")
        with self._patch_qcow2_setup(
            bd, fake_redis, blkinfo_side_effect=RuntimeError("lsblk failed")
        ):
            with self.assertRaises(RuntimeError) as ctx:
                bd.setup()

        self.assertEqual(str(ctx.exception), "lsblk failed")
        self.assertIsNone(bd.redis_lock)
        self.assertIsNone(bd._lock_renew_thread)
        self.assertIsNone(fake_redis.get("test_host-/dev/nbd0"))

    def test_SetupFailureWhenDetachFailsStopsRenewalWithoutReleasingLock(self):
        fake_redis = FakeStrictRedis(server_type="redis")
        bd = mount_utils.BlockDevice("/mock/disk.qcow2")
        captured_thread = None

        def fail_blkinfo():
            nonlocal captured_thread
            captured_thread = bd._lock_renew_thread
            raise RuntimeError("lsblk failed")

        def run_cmd(cmd, **_kwargs):
            if "--disconnect" in cmd:
                return subprocess.CompletedProcess(
                    args=cmd, stdout="", stderr="device busy", returncode=1
                )
            return subprocess.CompletedProcess(
                args=cmd, stdout="", stderr="", returncode=0
            )

        with (
            patch.object(mount_utils.BlockDevice, "LOCK_TIMEOUT_SECONDS", 30),
            patch.object(mount_utils.BlockDevice, "LOCK_RENEW_INTERVAL_SECONDS", 0.05),
            self._patch_qcow2_setup(
                bd,
                fake_redis,
                subprocess_side_effect=run_cmd,
                blkinfo_side_effect=fail_blkinfo,
            ),
        ):
            try:
                with self.assertRaises(RuntimeError) as ctx:
                    bd.setup()

                self.assertEqual(str(ctx.exception), "lsblk failed")
                self.assertIsNotNone(captured_thread)
                self.assertFalse(captured_thread.is_alive())
                self.assertIsNone(bd._lock_renew_thread)
                self.assertEqual(bd.blkdevice, "/dev/nbd0")
                self.assertIsNotNone(fake_redis.get("test_host-/dev/nbd0"))
            finally:
                bd._release_redis_lock()

    def test_SetupFailureOnNbdConnectReleasesRedisLockWithoutDetach(self):
        fake_redis = FakeStrictRedis(server_type="redis")
        bd = mount_utils.BlockDevice("/mock/disk.qcow2")
        commands = []

        def run_cmd(cmd, **_kwargs):
            commands.append(cmd)
            return subprocess.CompletedProcess(
                args=cmd, stdout="", stderr="not a qcow2 file", returncode=1
            )

        with self._patch_qcow2_setup(bd, fake_redis, subprocess_side_effect=run_cmd):
            with self.assertRaises(RuntimeError):
                bd.setup()

        self.assertIsNone(bd.blkdevice)
        self.assertIsNone(bd.redis_lock)
        self.assertIsNone(bd._lock_renew_thread)
        self.assertIsNone(fake_redis.get("test_host-/dev/nbd0"))
        self.assertFalse(any("--disconnect" in cmd for cmd in commands))

    def test_LockRenewalStopsWhenLockLost(self):
        fake_redis = FakeStrictRedis(server_type="redis")
        with (
            patch.object(mount_utils.BlockDevice, "LOCK_TIMEOUT_SECONDS", 30),
            patch.object(mount_utils.BlockDevice, "LOCK_RENEW_INTERVAL_SECONDS", 0.05),
        ):
            bd = self._setup_qcow2_block_device(fake_redis)
            try:
                renew_thread = bd._lock_renew_thread
                self.assertIsNotNone(renew_thread)
                with self.assertLogs(
                    "openrelik_worker_common.mount_utils", level="WARNING"
                ) as cm:
                    fake_redis.delete("test_host-/dev/nbd0")
                    renew_thread.join(timeout=1.5)

                self.assertFalse(renew_thread.is_alive())
                self.assertTrue(
                    any("Failed to reacquire Redis lock" in entry for entry in cm.output)
                )
            finally:
                bd._release_redis_lock()

    def test_LockRenewalRetriesAfterTransientError(self):
        fake_redis = FakeStrictRedis(server_type="redis")
        with (
            patch.object(mount_utils.BlockDevice, "LOCK_TIMEOUT_SECONDS", 30),
            patch.object(mount_utils.BlockDevice, "LOCK_RENEW_INTERVAL_SECONDS", 0.05),
        ):
            bd = self._setup_qcow2_block_device(fake_redis)
            try:
                renew_thread = bd._lock_renew_thread
                self.assertIsNotNone(renew_thread)
                real_reacquire = bd.redis_lock.reacquire
                failed_once = threading.Event()
                renewed_after_error = threading.Event()

                def flaky_reacquire():
                    if not failed_once.is_set():
                        fake_redis.pexpire("test_host-/dev/nbd0", 1000)
                        failed_once.set()
                        raise RedisConnectionError("redis temporarily unavailable")
                    result = real_reacquire()
                    renewed_after_error.set()
                    return result

                with (
                    self.assertLogs(
                        "openrelik_worker_common.mount_utils", level="WARNING"
                    ) as cm,
                    patch.object(bd.redis_lock, "reacquire", side_effect=flaky_reacquire),
                ):
                    self.assertTrue(renewed_after_error.wait(timeout=1.5))

                self.assertTrue(renew_thread.is_alive())
                self.assertGreater(fake_redis.pttl("test_host-/dev/nbd0"), 5000)
                self.assertTrue(
                    any("Error renewing Redis lock" in entry for entry in cm.output)
                )
            finally:
                bd._release_redis_lock()

    def test_UmountFailureStopsRenewalWithoutReleasingLock(self):
        fake_redis = FakeStrictRedis(server_type="redis")
        with (
            patch.object(mount_utils.BlockDevice, "LOCK_TIMEOUT_SECONDS", 30),
            patch.object(mount_utils.BlockDevice, "LOCK_RENEW_INTERVAL_SECONDS", 0.05),
        ):
            bd = self._setup_qcow2_block_device(fake_redis)
            try:
                renew_thread = bd._lock_renew_thread
                self.assertIsNotNone(renew_thread)
                self.assertTrue(renew_thread.is_alive())

                with patch(
                    "openrelik_worker_common.mount_utils.subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        args=[], stdout="", stderr="device busy", returncode=1
                    ),
                ):
                    with self.assertRaises(RuntimeError):
                        bd.umount()

                self.assertFalse(renew_thread.is_alive())
                self.assertIsNone(bd._lock_renew_thread)
                self.assertEqual(bd.blkdevice, "/dev/nbd0")
                self.assertIsNotNone(fake_redis.get("test_host-/dev/nbd0"))
            finally:
                bd._release_redis_lock()

    def test_UmountWhenRedisConnectionFailsOnRelease(self):
        fake_redis = FakeStrictRedis(server_type="redis")
        bd = self._setup_qcow2_block_device(fake_redis)

        with (
            patch(
                "openrelik_worker_common.mount_utils.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    args=[], stdout="", stderr="", returncode=0
                ),
            ),
            patch.object(
                bd.redis_lock,
                "release",
                side_effect=RedisConnectionError("connection reset"),
            ),
            self.assertLogs(
                "openrelik_worker_common.mount_utils", level="WARNING"
            ) as cm,
        ):
            bd.umount()

        self.assertTrue(
            any("Could not release Redis lock" in entry for entry in cm.output)
        )
        self.assertFalse(any(entry.startswith("ERROR:") for entry in cm.output))
        self.assertIsNone(bd.redis_lock)

    def test_LockRenewalStopsWhenBlockDeviceGarbageCollected(self):
        fake_redis = FakeStrictRedis(server_type="redis")
        with (
            patch.object(mount_utils.BlockDevice, "LOCK_TIMEOUT_SECONDS", 30),
            patch.object(mount_utils.BlockDevice, "LOCK_RENEW_INTERVAL_SECONDS", 60),
        ):
            bd = self._setup_qcow2_block_device(fake_redis)
            renew_thread = bd._lock_renew_thread
            self.assertIsNotNone(renew_thread)
            self.assertTrue(renew_thread.is_alive())

            del bd
            gc.collect()

            renew_thread.join(timeout=1.5)
            self.assertFalse(renew_thread.is_alive())
            # Lock stays in Redis to expire via TTL since the device was not detached.
            self.assertIsNotNone(fake_redis.get("test_host-/dev/nbd0"))


if __name__ == "__main__":
    unittest.main()
