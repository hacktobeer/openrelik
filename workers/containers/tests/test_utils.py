# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit test for OpenRelik container utils."""

import logging
import os
import subprocess
import tempfile
import unittest


from unittest import mock
from unittest.mock import patch

from src.utils import (
    CE_BINARY,
    container_root_exists,
    log_entry,
    mount_container,
    unmount_container,
)


class TestContainerWorkerUtils(unittest.TestCase):
    """Test container worker utils."""

    def setUp(self) -> None:
        """Set up test environment."""
        # Mock logger
        self.mock_logger = mock.MagicMock(specs=logging.Logger)
        self.patcher_logger = mock.patch("src.utils.logger", self.mock_logger)
        self.patcher_logger.start()

        # Mock log_entry
        self.mock_log_entry = mock.MagicMock()
        self.patcher_log_entry = mock.patch("src.utils.log_entry", self.mock_log_entry)
        self.patcher_log_entry.start()

        # Mock subprocess.run
        self.mock_subprocess_run = mock.MagicMock(specs=subprocess.run)
        self.patcher_subprocess = mock.patch(
            "src.utils.subprocess.run", self.mock_subprocess_run
        )
        self.patcher_subprocess.start()

        # Mock os.listdir
        self.mock_listdir = mock.MagicMock(specs=os.listdir)
        self.patcher_listdir = mock.patch("src.utils.os.listdir", self.mock_listdir)
        self.patcher_listdir.start()

        # Mock os.path.ismount
        self.mock_os_path_ismount = mock.MagicMock(specs=os.path.ismount)
        self.patcher_os_path_ismount = mock.patch(
            "src.utils.os.path.ismount", self.mock_os_path_ismount
        )
        self.patcher_os_path_ismount.start()

    def tearDown(self) -> None:
        """Tear down test environment."""
        self.patcher_logger.stop()
        self.patcher_subprocess.stop()
        self.patcher_listdir.stop()
        self.patcher_os_path_ismount.stop()

    def test_mount_container_success(self) -> None:
        """Mounts via --image-root without removed --namespace or --docker-managed flags."""
        container_id: str = "abc123edf"
        disk_mount_dir: str = "/mnt/abcdef"
        container_mount_dir: str = "/mnt/aabbcc"
        expected_command: list[str] = [
            CE_BINARY,
            "--image-root",
            disk_mount_dir,
            "mount",
            container_id,
            container_mount_dir,
        ]

        self.mock_subprocess_run.return_value = mock.MagicMock(
            returncode=0,
            stdout="mounted container",
            stderr="",
        )

        result: str | None = mount_container(
            container_id, disk_mount_dir, container_mount_dir
        )
        self.assertEqual(result, container_mount_dir)

        self.mock_subprocess_run.assert_called_once_with(
            expected_command,
            capture_output=True,
            check=True,
            text=True,
            timeout=60,
        )
        cmd = self.mock_subprocess_run.call_args.args[0]
        self.assertNotIn("--namespace", cmd)
        self.assertNotIn("--docker-managed", cmd)
        self.mock_logger.info.assert_any_call(
            "Successfully mounted container %s at %s",
            container_id,
            container_mount_dir,
        )

    def test_mount_container_failure_logs_stderr(self) -> None:
        """Logs exit code and stderr when mount command fails."""
        container_id: str = "abc123edf"
        disk_mount_dir: str = "/mnt/abcdef"
        container_mount_dir: str = "/mnt/aabbcc"
        expected_command: list[str] = [
            CE_BINARY,
            "--image-root",
            disk_mount_dir,
            "mount",
            container_id,
            container_mount_dir,
        ]

        expected_stderr: str = "mount command failed internally"
        self.mock_subprocess_run.side_effect = subprocess.CalledProcessError(
            returncode=1,
            cmd=" ".join(expected_command),
            stderr=expected_stderr,
        )

        result: str | None = mount_container(
            container_id, disk_mount_dir, container_mount_dir
        )
        self.assertIsNone(result)

        self.mock_subprocess_run.assert_called_once_with(
            expected_command,
            capture_output=True,
            check=True,
            text=True,
            timeout=60,
        )
        self.mock_logger.error.assert_any_call(
            "Container explorer failed to mount container %s from %s (exit %d): %s",
            container_id,
            disk_mount_dir,
            1,
            expected_stderr,
        )

    def test_mount_container_failure_falls_back_to_stdout(self) -> None:
        """Logs stdout when mount command fails with empty stderr."""
        container_id: str = "abc123edf"
        disk_mount_dir: str = "/mnt/abcdef"
        container_mount_dir: str = "/mnt/aabbcc"
        expected_command: list[str] = [
            CE_BINARY,
            "--image-root",
            disk_mount_dir,
            "mount",
            container_id,
            container_mount_dir,
        ]

        self.mock_subprocess_run.side_effect = subprocess.CalledProcessError(
            returncode=1,
            cmd=" ".join(expected_command),
            output='level=error msg="container not found"\n',
            stderr="",
        )

        result: str | None = mount_container(
            container_id, disk_mount_dir, container_mount_dir
        )
        self.assertIsNone(result)
        self.mock_logger.error.assert_any_call(
            "Container explorer failed to mount container %s from %s (exit %d): %s",
            container_id,
            disk_mount_dir,
            1,
            'level=error msg="container not found"',
        )

    def test_mount_container_timeout(self) -> None:
        """Returns None and logs error when mount command times out."""
        container_id: str = "abc123edf"
        disk_mount_dir: str = "/mnt/abcdef"
        container_mount_dir: str = "/mnt/aabbcc"
        expected_command: list[str] = [
            CE_BINARY,
            "--image-root",
            disk_mount_dir,
            "mount",
            container_id,
            container_mount_dir,
        ]

        self.mock_subprocess_run.side_effect = subprocess.TimeoutExpired(
            cmd=" ".join(expected_command), timeout=60
        )

        result: str | None = mount_container(
            container_id, disk_mount_dir, container_mount_dir
        )
        self.assertIsNone(result)

        self.mock_subprocess_run.assert_called_once()
        self.mock_logger.error.assert_any_call(
            "Timeout expired while mounting container %s from %s",
            container_id,
            disk_mount_dir,
        )

    def test_mount_container_file_not_found(self) -> None:
        """Returns None when ce binary does not exist."""
        container_id: str = "abc123edf"
        disk_mount_dir: str = "/mnt/abcdef"
        container_mount_dir: str = "/mnt/aabbcc"
        expected_command: list[str] = [
            CE_BINARY,
            "--image-root",
            disk_mount_dir,
            "mount",
            container_id,
            container_mount_dir,
        ]

        self.mock_subprocess_run.side_effect = FileNotFoundError(
            2, "No such file or directory", CE_BINARY
        )

        result: str | None = mount_container(
            container_id, disk_mount_dir, container_mount_dir
        )
        self.assertIsNone(result)

        self.mock_subprocess_run.assert_called_once_with(
            expected_command, capture_output=True, check=True, text=True, timeout=60
        )
        self.mock_logger.error.assert_any_call(
            "Container explorer binary %s does not exist.", CE_BINARY
        )

    def test_mount_container_permission_error(self) -> None:
        """Returns None when ce binary cannot be executed."""
        container_id: str = "abc123edf"
        disk_mount_dir: str = "/mnt/abcdef"
        container_mount_dir: str = "/mnt/aabbcc"
        expected_command: list[str] = [
            CE_BINARY,
            "--image-root",
            disk_mount_dir,
            "mount",
            container_id,
            container_mount_dir,
        ]

        self.mock_subprocess_run.side_effect = PermissionError("Permission denied")

        result: str | None = mount_container(
            container_id, disk_mount_dir, container_mount_dir
        )
        self.assertIsNone(result)

        self.mock_subprocess_run.assert_called_once_with(
            expected_command,
            capture_output=True,
            check=True,
            text=True,
            timeout=60,
        )
        self.mock_logger.error.assert_any_call(
            "Permission denied to execute container-explorer binary."
        )

    def test_mount_container_exception(self) -> None:
        """Propagates unexpected exceptions from subprocess.run."""
        container_id: str = "abc123edf"
        disk_mount_dir: str = "/mnt/abcdef"
        container_mount_dir: str = "/mnt/aabbcc"
        expected_exception = Exception("A very generic unhandled test exception")
        expected_command: list[str] = [
            CE_BINARY,
            "--image-root",
            disk_mount_dir,
            "mount",
            container_id,
            container_mount_dir,
        ]

        self.mock_subprocess_run.side_effect = expected_exception

        with self.assertRaises(Exception) as context_manager:
            mount_container(container_id, disk_mount_dir, container_mount_dir)

        self.assertIs(context_manager.exception, expected_exception)

        self.mock_subprocess_run.assert_called_once_with(
            expected_command,
            capture_output=True,
            check=True,
            text=True,
            timeout=60,
        )

    def test_unmount_container_success(self) -> None:
        """Test successful unmount_container."""
        container_id: str = "test_id"
        container_mount_dir: str = "/mnt/container123"
        self.mock_os_path_ismount.return_value = True
        self.mock_subprocess_run.return_value = mock.MagicMock(returncode=0)

        unmount_container(container_id, container_mount_dir)

        self.mock_os_path_ismount.assert_called_once_with(container_mount_dir)
        self.mock_subprocess_run.assert_called_once_with(
            ["umount", container_mount_dir],
            capture_output=True,
            check=True,
            text=True,
            timeout=60,
        )
        self.mock_logger.info.assert_any_call(
            "Successfully unmounted container mountpoint %s", container_mount_dir
        )
        self.mock_log_entry.assert_not_called()

    def test_unmount_container_not_a_mountpoint(self) -> None:
        """Test unmount_container when path is not a mountpoint."""
        container_id: str = "test_id"
        container_mount_dir: str = "/mnt/not_mounted"
        self.mock_os_path_ismount.return_value = False

        unmount_container(container_id, container_mount_dir)

        self.mock_os_path_ismount.assert_called_once_with(container_mount_dir)
        self.mock_subprocess_run.assert_not_called()
        self.mock_logger.debug.assert_any_call(
            "Container mountpoint %s for container %s does not exist",
            container_mount_dir,
            container_id,
        )
        self.mock_log_entry.assert_not_called()

    def test_unmount_container_empty_mount_dir(self) -> None:
        """Test unmount_container with an empty mount directory string."""
        container_id: str = "test_id"
        unmount_container(container_id, "")
        self.mock_os_path_ismount.assert_not_called()
        self.mock_subprocess_run.assert_not_called()
        self.mock_logger.debug.assert_any_call(
            "Container mountpoint %s for container %s does not exist",
            "",
            container_id,
        )

    def test_unmount_container_none_mount_dir(self) -> None:
        """Test unmount_container with None as mount directory string."""
        container_id: str = "test_id"
        unmount_container(container_id, None)  # type: ignore
        self.mock_os_path_ismount.assert_not_called()
        self.mock_subprocess_run.assert_not_called()
        self.mock_logger.debug.assert_any_call(
            "Container mountpoint %s for container %s does not exist",
            None,
            container_id,
        )

    def test_unmount_container_failure(self) -> None:
        """Test unmount_container when umount command fails."""
        container_id: str = "test_id"
        container_mount_dir: str = "/mnt/container123"
        self.mock_os_path_ismount.return_value = True

        unmount_command: list[str] = [
            "umount",
            container_mount_dir,
        ]

        expected_stderr: str = "umount command failed internally"

        self.mock_subprocess_run.side_effect = subprocess.CalledProcessError(
            returncode=1, cmd=" ".join(unmount_command), stderr=expected_stderr
        )

        unmount_container(container_id, container_mount_dir)

        self.mock_subprocess_run.assert_called_once_with(
            unmount_command,
            capture_output=True,
            check=True,
            text=True,
            timeout=60,
        )
        self.mock_logger.error.assert_any_call(
            "Exception occurred while unmounting: %s: %s",
            container_mount_dir,
            expected_stderr,
        )

    def test_unmount_container_timeout(self) -> None:
        """Test unmount_container when umount command times out."""
        container_id: str = "test_id"
        container_mount_dir: str = "/mnt/container123"
        self.mock_os_path_ismount.return_value = True
        self.mock_subprocess_run.side_effect = subprocess.TimeoutExpired(
            cmd="umount", timeout=60
        )

        unmount_container(container_id, container_mount_dir)

        self.mock_subprocess_run.assert_called_once()
        self.mock_logger.error.assert_any_call(
            "Timeout expired while unmounting %s",
            container_mount_dir,
        )
        self.mock_log_entry.assert_not_called()

    @patch("src.utils.open", new_callable=mock.mock_open)
    def test_log_entry_success(self, mock_open_file) -> None:
        """Test successful log_entry."""
        mock_log_file_instance = mock.MagicMock()
        mock_log_file_instance.path = "/fake/output/test.log"
        message: str = "This is a test log message."

        log_entry(mock_log_file_instance, message)

        mock_open_file.assert_called_once_with(
            mock_log_file_instance.path, "a", encoding="utf-8"
        )
        # Check that write was called with the message and then with a newline
        mock_open_file().write.assert_any_call(message)
        mock_open_file().write.assert_any_call("\n")
        self.mock_logger.error.assert_not_called()

    @patch("src.utils.open", new_callable=mock.mock_open)
    def test_log_entry_file_not_found_error(self, mock_open_file) -> None:
        """Test log_entry with FileNotFoundError."""
        mock_log_file_instance = mock.MagicMock()
        mock_log_file_instance.path = "/fake/output/non_existent_dir/test.log"
        message: str = "This message won't be written due to FileNotFoundError."
        exception_instance = FileNotFoundError("File not found")

        mock_open_file.side_effect = exception_instance

        log_entry(mock_log_file_instance, message)

        mock_open_file.assert_called_once_with(
            mock_log_file_instance.path, "a", encoding="utf-8"
        )
        self.mock_logger.error.assert_called_once_with(
            "Failed to write to log file %s: %s",
            mock_log_file_instance.path,
            exception_instance,
        )
        self.mock_logger.info.assert_called_once_with(
            "Original log message: %s", message
        )

    @patch("src.utils.open", new_callable=mock.mock_open)
    def test_log_entry_permission_error(self, mock_open_file) -> None:
        """Test log_entry with PermissionError."""
        mock_log_file_instance = mock.MagicMock()
        mock_log_file_instance.path = "/fake/output/permission_denied.log"
        message: str = "This message won't be written due to PermissionError."
        exception_instance = PermissionError("Permission denied")

        mock_open_file.side_effect = exception_instance

        log_entry(mock_log_file_instance, message)

        mock_open_file.assert_called_once_with(
            mock_log_file_instance.path, "a", encoding="utf-8"
        )
        self.mock_logger.error.assert_called_once_with(
            "Failed to write to log file %s: %s",
            mock_log_file_instance.path,
            exception_instance,
        )
        self.mock_logger.info.assert_called_once_with(
            "Original log message: %s", message
        )

    @patch("src.utils.open", new_callable=mock.mock_open)
    def test_log_entry_os_error(self, mock_open_file) -> None:
        """Test log_entry with a generic OSError."""
        mock_log_file_instance = mock.MagicMock()
        mock_log_file_instance.path = "/fake/output/os_error.log"
        message: str = "This message won't be written due to OSError."
        exception_instance = OSError("Some OS error")

        mock_open_file.side_effect = exception_instance

        log_entry(mock_log_file_instance, message)

        mock_open_file.assert_called_once_with(
            mock_log_file_instance.path, "a", encoding="utf-8"
        )
        self.mock_logger.error.assert_called_once_with(
            "Failed to write to log file %s: %s",
            mock_log_file_instance.path,
            exception_instance,
        )
        self.mock_logger.info.assert_called_once_with(
            "Original log message: %s", message
        )


class TestContainerRootExists(unittest.TestCase):
    """Tests for container_root_exists against direct candidate paths."""

    def test_var_lib_docker_valid(self) -> None:
        """Detects Docker root under var/lib/docker."""
        with tempfile.TemporaryDirectory() as mountpoint:
            os.makedirs(os.path.join(mountpoint, "var", "lib", "docker", "containers"))
            self.assertTrue(container_root_exists(mountpoint))

    def test_var_lib_containerd_valid_containers_dir(self) -> None:
        """Detects containerd root under var/lib/containerd with 'containers' dir."""
        with tempfile.TemporaryDirectory() as mountpoint:
            os.makedirs(
                os.path.join(mountpoint, "var", "lib", "containerd", "containers")
            )
            self.assertTrue(container_root_exists(mountpoint))

    def test_var_lib_containerd_valid_content_dir(self) -> None:
        """Detects containerd root with 'io.containerd.content.v1.content' dir."""
        with tempfile.TemporaryDirectory() as mountpoint:
            os.makedirs(
                os.path.join(
                    mountpoint,
                    "var",
                    "lib",
                    "containerd",
                    "io.containerd.content.v1.content",
                )
            )
            self.assertTrue(container_root_exists(mountpoint))

    def test_dedicated_var_partition_lib_roots(self) -> None:
        """Detects lib/docker and lib/containerd when /var is mounted directly."""
        with tempfile.TemporaryDirectory() as mountpoint:
            os.makedirs(os.path.join(mountpoint, "lib", "docker", "containers"))
            self.assertTrue(container_root_exists(mountpoint))

        with tempfile.TemporaryDirectory() as mountpoint:
            os.makedirs(
                os.path.join(
                    mountpoint,
                    "lib",
                    "containerd",
                    "io.containerd.content.v1.content",
                )
            )
            self.assertTrue(container_root_exists(mountpoint))

    def test_cos_stateful_partition_var_overlay_roots(self) -> None:
        """Detects GKE Container-Optimized OS var_overlay roots when stateful partition is mounted directly."""
        with tempfile.TemporaryDirectory() as mountpoint:
            os.makedirs(
                os.path.join(mountpoint, "var_overlay", "lib", "docker", "containers")
            )
            self.assertTrue(container_root_exists(mountpoint))

        with tempfile.TemporaryDirectory() as mountpoint:
            os.makedirs(
                os.path.join(
                    mountpoint,
                    "var_overlay",
                    "lib",
                    "containerd",
                    "io.containerd.content.v1.content",
                )
            )
            self.assertTrue(container_root_exists(mountpoint))

    def test_cos_stateful_partition_roots(self) -> None:
        """Detects GKE Container-Optimized OS stateful_partition container roots."""
        with tempfile.TemporaryDirectory() as mountpoint:
            os.makedirs(
                os.path.join(
                    mountpoint,
                    "mnt",
                    "stateful_partition",
                    "var",
                    "lib",
                    "containerd",
                    "io.containerd.content.v1.content",
                )
            )
            self.assertTrue(container_root_exists(mountpoint))

    def test_no_valid_markers_returns_false(self) -> None:
        """Returns False when candidate directories lack container root markers."""
        with tempfile.TemporaryDirectory() as mountpoint:
            os.makedirs(os.path.join(mountpoint, "var", "lib", "docker", "tmp"))
            os.makedirs(os.path.join(mountpoint, "var", "lib", "containerd", "tmpmounts"))
            self.assertFalse(container_root_exists(mountpoint))

    def test_non_existent_dirs_returns_false(self) -> None:
        """Returns False when mountpoint has no candidate directories or does not exist."""
        with tempfile.TemporaryDirectory() as mountpoint:
            # Arbitrary unrelated directory named docker should not match.
            os.makedirs(os.path.join(mountpoint, "home", "user", "docker", "containers"))
            self.assertFalse(container_root_exists(mountpoint))
            non_existent = os.path.join(mountpoint, "does_not_exist")
            self.assertFalse(container_root_exists(non_existent))

    def test_out_of_mount_symlinks_rejected(self) -> None:
        """Rejects symlinks inside untrusted disk images that escape mountpoint."""
        with (
            tempfile.TemporaryDirectory() as base_dir,
            tempfile.TemporaryDirectory() as outside_dir,
        ):
            mountpoint = os.path.join(base_dir, "mnt")
            sibling_outside = os.path.join(base_dir, "mnt_outside")
            os.makedirs(os.path.join(mountpoint, "var", "lib"))
            os.makedirs(os.path.join(outside_dir, "containers"))
            os.makedirs(os.path.join(sibling_outside, "containers"))

            # Direct symlink to an outside directory containing marker.
            os.symlink(
                outside_dir, os.path.join(mountpoint, "var", "lib", "docker")
            )
            # Sibling prefix path (mnt vs mnt_outside) must also be rejected.
            os.symlink(
                sibling_outside, os.path.join(mountpoint, "var", "lib", "containerd")
            )
            # Ancestor symlink (lib -> outside_dir) must also be rejected.
            os.makedirs(os.path.join(outside_dir, "docker", "containers"))
            os.symlink(outside_dir, os.path.join(mountpoint, "lib"))

            self.assertFalse(container_root_exists(mountpoint))

    def test_in_mount_symlink_allowed(self) -> None:
        """Allows symlinks that resolve strictly within mountpoint."""
        with tempfile.TemporaryDirectory() as mountpoint:
            real_root = os.path.join(mountpoint, "data", "docker")
            os.makedirs(os.path.join(real_root, "containers"))
            os.makedirs(os.path.join(mountpoint, "var", "lib"))
            os.symlink(
                os.path.join("..", "..", "data", "docker"),
                os.path.join(mountpoint, "var", "lib", "docker"),
            )
            self.assertTrue(container_root_exists(mountpoint))

    @patch("src.utils.os.listdir", side_effect=PermissionError("permission denied"))
    def test_oserror_on_listdir_handled(self, _mock_listdir) -> None:
        """Handles OSError when listing a candidate directory."""
        with tempfile.TemporaryDirectory() as mountpoint:
            os.makedirs(os.path.join(mountpoint, "var", "lib", "docker"))
            self.assertFalse(container_root_exists(mountpoint))


if __name__ == "__main__":
    unittest.main()
