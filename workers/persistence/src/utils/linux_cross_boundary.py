# Copyright 2026 Google LLC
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
"""Linux cross-boundary correlation module.

Detects privilege boundary violations where system-level configurations
(systemd services, system crontabs, init scripts, PAM/sudoers, etc.) execute
binaries or scripts located in user home directories (/home/<user>/...) or
world-writable temporary paths (/tmp/..., /var/tmp/..., /dev/shm/...).
"""

from __future__ import annotations

import posixpath
import re
from typing import Any

from src.utils.linux_heuristics import (
    extract_executed_temp_path,
    extract_executed_user_home_path,
)
from src.utils.models import AnalysisTarget, Finding, RiskLevel, normalize_virtual_path

SYSTEM_CONFIG_PREFIXES: tuple[str, ...] = (
    "/etc/",
    "/lib/",
    "/usr/lib/",
)

SPOOL_CRON_PREFIXES: tuple[str, ...] = (
    "/var/spool/cron/",
    "/var/cron/",
)

SYSTEM_CANDIDATE_GLOBS: list[str] = [
    "/etc/systemd/system/*.service",
    "/etc/systemd/system/**/*.service",
    "/lib/systemd/system/*.service",
    "/usr/lib/systemd/system/*.service",
    "/etc/crontab",
    "/etc/cron.d/*",
    "/etc/cron.daily/*",
    "/etc/cron.hourly/*",
    "/etc/cron.weekly/*",
    "/etc/cron.monthly/*",
    "/etc/anacrontab",
    "/var/spool/cron/*",
    "/var/spool/cron/crontabs/*",
    "/var/cron/*",
    "/var/cron/tabs/*",
    "/etc/rc.local",
    "/etc/init.d/*",
    "/etc/sudoers",
    "/etc/sudoers.d/*",
    "/etc/xdg/autostart/*.desktop",
]


def extract_user_home_path(text: str) -> tuple[str, str] | None:
    """Extract an executed (/home/<user>/<path>, <user>) tuple from text if present."""
    return extract_executed_user_home_path(text)


def extract_temp_path(text: str) -> str | None:
    """Extract an executed (/tmp/..., /var/tmp/..., or /dev/shm/...) path from text if present."""
    return extract_executed_temp_path(text)


def is_system_config_path(path: str) -> bool:
    """Check if virtual path represents a system-level configuration.

    Args:
        path: Virtual path string to test.

    Returns:
        True if the path represents a system-level location, False otherwise.
    """
    if not path:
        return False
    norm = normalize_virtual_path(path)
    if norm.startswith(("/home/", "/root/")):
        return False
    if norm.startswith(SPOOL_CRON_PREFIXES):
        return posixpath.basename(norm) == "root"
    return any(norm.startswith(prefix) for prefix in SYSTEM_CONFIG_PREFIXES)


_INIT_RC_PATH_RE: re.Pattern[str] = re.compile(
    r"(?:^|/)(?:init\.d|rc\.local|rc[0-6s]\.d|rc\.d)(?:/|$)"
)
_SEARCH_DETAIL_KEYS: tuple[str, ...] = (
    "target_binary_path",
    "target_path",
    "exec_start",
    "exec",
    "command",
    "script",
    "symlink_target",
)


def _detect_config_type(path: str, category: str = "") -> tuple[str, str, bool, bool]:
    """Detect configuration type (category prefix, technique_id, is_systemd, is_cron).

    Args:
        path: Virtual configuration path.
        category: Existing finding category if available.

    Returns:
        Tuple of (promoted_category, technique_id, is_systemd, is_cron).
    """
    norm_path = normalize_virtual_path(path).lower()
    cat_lower = category.lower()

    if (
        "systemd" in cat_lower
        or "systemd" in norm_path
        or norm_path.endswith((".service", ".timer", ".socket"))
    ):
        return "cross_boundary_systemd", "T1543.002", True, False

    if "cron" in cat_lower or "cron" in norm_path or "anacron" in norm_path:
        return "cross_boundary_cron", "T1053.003", False, True

    if (
        "shell" in cat_lower
        or norm_path
        in ("/etc/profile", "/etc/bash.bashrc", "/etc/bashrc", "/etc/zshrc")
        or norm_path.startswith(("/etc/profile.d/", "/etc/zsh/"))
    ):
        return "cross_boundary_shell", "T1546.004", False, False

    if (
        "init" in cat_lower
        or "rc_local" in cat_lower
        or _INIT_RC_PATH_RE.search(norm_path)
    ):
        return "cross_boundary_init", "T1037.004", False, False

    if (
        "autostart" in cat_lower
        or norm_path.endswith(".desktop")
        or "autostart" in norm_path
    ):
        return "cross_boundary_autostart", "T1547.013", False, False

    if "sudoers" in cat_lower or "sudoers" in norm_path:
        return "cross_boundary_sudoers", "T1548.003", False, False

    if "pam" in cat_lower or "pam.d" in norm_path or norm_path.startswith("/etc/pam"):
        return "cross_boundary_pam", "T1556.003", False, False

    if (
        "ld_preload" in cat_lower
        or "ld_so_conf" in cat_lower
        or "ld.so.preload" in norm_path
        or "ld.so.conf" in norm_path
    ):
        return "cross_boundary_ld_preload", "T1574.006", False, False

    base = category.replace("cross_boundary_", "") if category else "config"
    return f"cross_boundary_{base}", "T1543.002", False, False


def _ensure_flags(details: dict[str, Any], flags_to_add: list[str]) -> None:
    """Ensure specified flags are present in details['flags'].

    Args:
        details: Finding details dictionary to update.
        flags_to_add: List of flag strings to ensure are present.
    """
    raw_flags = details.setdefault("flags", [])
    if isinstance(raw_flags, str):
        flag_list = [raw_flags]
        details["flags"] = flag_list
    elif isinstance(raw_flags, list):
        flag_list = raw_flags
    else:
        flag_list = list(raw_flags)
        details["flags"] = flag_list

    for flag in flags_to_add:
        if flag not in flag_list:
            flag_list.append(flag)


def _extract_executable_lines(content: str, path: str = "") -> list[str]:
    """Extract candidate command execution lines from configuration text.

    Strips comments and non-command configuration directives so comments or
    benign environment variables do not trigger false positive detections.

    Args:
        content: Raw configuration file content.
        path: Optional path to identify file type.

    Returns:
        List of executable command lines or directives.
    """
    executable_lines: list[str] = []
    norm_path = path.lower()
    is_systemd = (
        norm_path.endswith((".service", ".timer", ".socket")) or "systemd" in norm_path
    )
    is_desktop = norm_path.endswith(".desktop") or "autostart" in norm_path

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue

        if is_systemd:
            if line.startswith(
                (
                    "ExecStart=",
                    "ExecStartPre=",
                    "ExecStartPost=",
                    "ExecStop=",
                    "ExecReload=",
                )
            ):
                executable_lines.append(line.split("=", 1)[1].strip())
        elif is_desktop:
            if line.startswith(("Exec=", "TryExec=")):
                executable_lines.append(line.split("=", 1)[1].strip())
        else:
            # For crontabs, init scripts, sudoers: skip comment lines and pure env assignments
            if line.startswith("Environment=") or (
                "=" in line
                and not line.startswith("/")
                and " " not in line.split("=")[0]
                and not any(k in line for k in ("(", ")", "ALL", "NOPASSWD", "export"))
            ):
                continue
            executable_lines.append(line)

    return executable_lines


def _search_finding_for_user_home(finding: Finding) -> tuple[str, str] | None:
    """Search finding details and raw_content for a user home path.

    Args:
        finding: The finding object to inspect.

    Returns:
        Tuple of (user_home_path, username) if found, or None.
    """
    target_entry = finding.details.get("target_path")
    if isinstance(target_entry, str):
        norm_tp = normalize_virtual_path(target_entry)
        if norm_tp.startswith("/home/"):
            parts = norm_tp.split("/")
            if len(parts) >= 3 and parts[2]:
                return target_entry.strip(), parts[2]
        return None

    # Check common detail fields first
    for key in _SEARCH_DETAIL_KEYS:
        val = finding.details.get(key)
        if isinstance(val, str):
            res = extract_user_home_path(val)
            if res:
                return res

    if finding.decoded_payload:
        res = extract_user_home_path(finding.decoded_payload)
        if res:
            return res

    # Check executable lines of raw_content (ignoring comments)
    if finding.raw_content:
        for line in _extract_executable_lines(finding.raw_content, finding.path):
            res = extract_user_home_path(line)
            if res:
                return res

    return None


def _search_finding_for_temp_path(finding: Finding) -> str | None:
    """Search finding details and raw_content for a temp path.

    Args:
        finding: The finding object to inspect.

    Returns:
        Temporary path string if found, or None.
    """
    target_entry = finding.details.get("target_path")
    if isinstance(target_entry, str):
        norm_tp = normalize_virtual_path(target_entry)
        if norm_tp in (
            "/tmp",
            "/var/tmp",
            "/dev/shm",
            "/run/shm",
        ) or norm_tp.startswith(("/tmp/", "/var/tmp/", "/dev/shm/", "/run/shm/")):
            return target_entry.strip()
        return None

    for key in _SEARCH_DETAIL_KEYS:
        val = finding.details.get(key)
        if isinstance(val, str):
            res = extract_temp_path(val)
            if res:
                return res

    if finding.decoded_payload:
        res = extract_temp_path(finding.decoded_payload)
        if res:
            return res

    if finding.raw_content:
        for line in _extract_executable_lines(finding.raw_content, finding.path):
            res = extract_temp_path(line)
            if res:
                return res

    return None


def _enrich_home_finding(finding: Finding, target_path: str, target_user: str) -> None:
    """Enrich an existing finding with cross-boundary user home attributes.

    Args:
        finding: The finding object to enrich in-place.
        target_path: Target binary or script path inside /home/<user>/*.
        target_user: Extracted username owning the target binary.
    """
    promoted_cat, default_technique, is_systemd, is_cron = _detect_config_type(
        finding.path, finding.category
    )
    finding.risk_level = RiskLevel.CRITICAL
    finding.category = promoted_cat
    if not finding.technique_id:
        finding.technique_id = default_technique

    finding.details["system_config_path"] = finding.path
    finding.details["target_binary_path"] = target_path
    finding.details["target_binary_owner"] = target_user

    if is_systemd:
        _ensure_flags(
            finding.details,
            ["SYSTEM_SERVICE_POINTS_TO_USER_HOME", "NON_ROOT_USER_PATH"],
        )
        if "service_name" not in finding.details and finding.path:
            finding.details["service_name"] = posixpath.basename(finding.path)
    else:
        flags_to_add = ["CROSS_BOUNDARY_USER_HOME_EXECUTION", "NON_ROOT_USER_PATH"]
        if is_cron:
            flags_to_add.append("SYSTEM_CRON_POINTS_TO_USER_HOME")
        _ensure_flags(finding.details, flags_to_add)


def _enrich_temp_finding(finding: Finding, temp_path: str) -> None:
    """Enrich an existing finding with cross-boundary temp path attributes.

    Args:
        finding: The finding object to enrich in-place.
        temp_path: Target binary or script path inside temporary directory.
    """
    promoted_cat, default_technique, is_systemd, is_cron = _detect_config_type(
        finding.path, finding.category
    )
    finding.risk_level = RiskLevel.CRITICAL
    finding.category = promoted_cat
    if not finding.technique_id:
        finding.technique_id = default_technique

    finding.details["system_config_path"] = finding.path
    finding.details["target_binary_path"] = temp_path

    if is_systemd:
        _ensure_flags(
            finding.details,
            ["SUSPICIOUS_PATH_TMP", "CROSS_BOUNDARY_TEMP_EXECUTION"],
        )
        if "service_name" not in finding.details and finding.path:
            finding.details["service_name"] = posixpath.basename(finding.path)
    elif is_cron:
        _ensure_flags(
            finding.details,
            ["CRON_EXECUTES_FROM_TMP", "CROSS_BOUNDARY_TEMP_EXECUTION"],
        )
    else:
        _ensure_flags(finding.details, ["CROSS_BOUNDARY_TEMP_EXECUTION"])


def _extract_exec_start_from_content(content: str) -> str | None:
    """Extract ExecStart directive value from systemd unit content.

    Args:
        content: Raw unit file text content.

    Returns:
        ExecStart value string if present, or None.
    """
    for line in content.splitlines():
        clean = line.strip()
        if clean.startswith("ExecStart="):
            return clean.split("=", 1)[1].strip()
    return None


def analyze_cross_boundary(
    target: AnalysisTarget | None = None,
    existing_findings: list[Finding] | None = None,
) -> list[Finding]:
    """Inspect and correlate cross-boundary persistence mechanisms.

    Examines existing findings from system configurations and scans target files
    for system-level services or tasks executing files in user home directories
    (/home/<username>/...) or temporary directories (/tmp, /var/tmp, /dev/shm).

    Args:
        target: The analysis target containing file access methods.
        existing_findings: Optional list of findings already generated by parsers.

    Returns:
        List of findings including enriched existing findings and newly
        discovered cross-boundary findings.
    """
    results: list[Finding] = list(existing_findings or [])
    handled_paths: set[str] = set()
    handled_physical: set[str] = set()

    # 1. Inspect and enrich existing findings
    for finding in results:
        norm_path = normalize_virtual_path(finding.path)
        handled_paths.add(norm_path)
        if target is not None:
            phys = target.get_physical_path(norm_path)
            if phys is not None:
                handled_physical.add(phys)

        if (
            not is_system_config_path(norm_path)
            or finding.category == "sshd_config_override"
        ):
            continue

        home_res = _search_finding_for_user_home(finding)
        if home_res:
            target_path, target_user = home_res
            _enrich_home_finding(finding, target_path, target_user)
            continue

        temp_res = _search_finding_for_temp_path(finding)
        if temp_res:
            _enrich_temp_finding(finding, temp_res)

    # 2. If target is provided, scan remaining system configuration files
    if target is not None:
        candidate_paths: set[str] = set()

        for pattern in SYSTEM_CANDIDATE_GLOBS:
            for vpath in target.glob(pattern):
                norm_v = normalize_virtual_path(vpath)
                if is_system_config_path(norm_v) and norm_v not in handled_paths:
                    candidate_paths.add(norm_v)

        for vpath in sorted(candidate_paths):
            phys = target.get_physical_path(vpath)
            if phys is not None:
                if phys in handled_physical:
                    continue
                handled_physical.add(phys)

            content = target.read_text(vpath)
            if not content:
                continue

            exec_lines = _extract_executable_lines(content, vpath)
            if not exec_lines:
                continue

            combined_exec = "\n".join(exec_lines)
            home_res = extract_user_home_path(combined_exec)
            if home_res:
                target_path, target_user = home_res
                new_finding = Finding(path=vpath, raw_content=content)
                _enrich_home_finding(new_finding, target_path, target_user)
                if new_finding.category == "cross_boundary_systemd":
                    exec_val = _extract_exec_start_from_content(content)
                    if exec_val:
                        new_finding.details["exec_start"] = exec_val
                results.append(new_finding)
                handled_paths.add(vpath)
                continue

            temp_res = extract_temp_path(combined_exec)
            if temp_res:
                new_finding = Finding(path=vpath, raw_content=content)
                _enrich_temp_finding(new_finding, temp_res)
                if new_finding.category == "cross_boundary_systemd":
                    exec_val = _extract_exec_start_from_content(content)
                    if exec_val:
                        new_finding.details["exec_start"] = exec_val
                results.append(new_finding)
                handled_paths.add(vpath)

    return results


__all__ = [
    "analyze_cross_boundary",
    "extract_temp_path",
    "extract_user_home_path",
    "is_system_config_path",
]
