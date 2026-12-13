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

"""Utility for exporting containers."""

import logging
import os
import subprocess

from typing import Any, Optional

from openrelik_worker_common.file_utils import OutputFile

logger: logging.Logger = logging.getLogger(__name__)

CE_BINARY = "/opt/container-explorer/bin/ce"

# Container worker support inputs.
COMPATIBLE_INPUTS: dict[str, Any] = {
    "data_types": [],
    "mime_types": [],
    "filenames": ["*.img", "*.raw", "*.dd", "*.qcow3", "*.qcow2", "*.qcow"],
}


def log_entry(log_file: OutputFile, message: str) -> None:
    """Appends logs line to a log file.

    Args:
        log_file: log file.
        message: log message.
    """
    try:
        with open(log_file.path, "a", encoding="utf-8") as log_writer:
            log_writer.write(message)
            log_writer.write("\n")
    except (FileNotFoundError, PermissionError, OSError) as e:
        logger.error("Failed to write to log file %s: %s", log_file.path, e)
        logger.info("Original log message: %s", message)


def mount_container(
    container_id: str,
    disk_mount_dir: str,
    container_mount_dir: str,
) -> str | None:
    """Mounts specified container ID and returns the container mount point.

    Args:
        container_id: ID of the container to be mounted.
        disk_mount_dir: Mount point of the disk containing the container.
        container_mount_dir: Path to mount the container.

    Returns:
        Path where container is mounted or None.
    """
    command: list[str] = [
        CE_BINARY,
        "--image-root",
        disk_mount_dir,
        "mount",
        container_id,
        container_mount_dir,
    ]
    logger.info(
        "Attempting to mount container %s from %s to %s",
        container_id,
        disk_mount_dir,
        container_mount_dir,
    )
    logger.debug("Container mount command: %s", " ".join(command))

    try:
        subprocess.run(
            command,
            capture_output=True,
            check=True,
            text=True,
            timeout=60,
        )

        logger.info(
            "Successfully mounted container %s at %s",
            container_id,
            container_mount_dir,
        )
        return container_mount_dir
    except FileNotFoundError as e:
        logger.error("Container explorer binary %s does not exist.", e.filename)
    except PermissionError:
        logger.error("Permission denied to execute container-explorer binary.")
    except subprocess.TimeoutExpired:
        logger.error(
            "Timeout expired while mounting container %s from %s",
            container_id,
            disk_mount_dir,
        )
    except subprocess.CalledProcessError as e:
        details = (e.stderr or e.stdout or "").strip()
        logger.error(
            "Container explorer failed to mount container %s from %s (exit %d): %s",
            container_id,
            disk_mount_dir,
            e.returncode,
            details,
        )

    return None


def unmount_container(
    container_id: str, container_mount_dir: str, log_file: Optional[OutputFile] = None
) -> None:
    """Safely unmounts a container mount points."""
    if not container_mount_dir or not os.path.ismount(container_mount_dir):
        logger.debug(
            "Container mountpoint %s for container %s does not exist",
            container_mount_dir,
            container_id,
        )
        return None

    logger.info("Unmounting container mountpoint %s", container_mount_dir)
    unmount_command: list[str] = ["umount", container_mount_dir]
    try:
        subprocess.run(
            unmount_command,
            capture_output=True,
            check=True,
            text=True,
            timeout=60,
        )

        logger.info(
            "Successfully unmounted container mountpoint %s", container_mount_dir
        )
    except subprocess.TimeoutExpired:
        logger.error("Timeout expired while unmounting %s", container_mount_dir)
    except subprocess.CalledProcessError as e:
        logger.error(
            "Exception occurred while unmounting: %s: %s",
            container_mount_dir,
            e.stderr,
        )

    return None


_CONTAINER_ROOT_CANDIDATES: tuple[str, ...] = (
    os.path.join("var", "lib", "containerd"),
    os.path.join("var", "lib", "docker"),
    # Dedicated /var partition mounted directly at mountpoint:
    os.path.join("lib", "containerd"),
    os.path.join("lib", "docker"),
    # GKE Container-Optimized OS stateful partition mounted directly at mountpoint:
    os.path.join("var_overlay", "lib", "containerd"),
    os.path.join("var_overlay", "lib", "docker"),
    # GKE Container-Optimized OS stateful partition under root:
    os.path.join("mnt", "stateful_partition", "var", "lib", "containerd"),
    os.path.join("mnt", "stateful_partition", "var", "lib", "docker"),
)

_CONTAINER_ROOT_MARKERS: frozenset[str] = frozenset(
    {"containers", "io.containerd.content.v1.content"}
)


def container_root_exists(mountpoint: str) -> bool:
    """Checks if mountpoint has a default containerd or Docker root directory."""
    mountpoint_real = os.path.realpath(mountpoint)
    for rel_path in _CONTAINER_ROOT_CANDIDATES:
        candidate = os.path.join(mountpoint, rel_path)
        candidate_real = os.path.realpath(candidate)
        # Prevent symlinks inside untrusted disk images from escaping mountpoint.
        if os.path.commonpath([mountpoint_real, candidate_real]) != mountpoint_real:
            continue
        if not os.path.isdir(candidate_real):
            continue
        try:
            entries = os.listdir(candidate_real)
        except OSError as err:
            logger.debug("Unable to list %s: %s", candidate_real, err)
            continue
        if _CONTAINER_ROOT_MARKERS.intersection(entries):
            logger.debug("Container root directory identified %s", candidate)
            return True
    return False
