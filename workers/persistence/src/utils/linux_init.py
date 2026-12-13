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
"""Linux Init & Startup Scripts (rc.local, init.d, rc[0-6].d) Parser submodule."""

from __future__ import annotations

import posixpath
import re
from typing import Any

from src.utils.linux_heuristics import (
    BASE64_CMD_PATTERN,
    decode_inline_base64,
    extract_executed_temp_path,
    extract_executed_user_home_path,
    has_download_cradle,
    has_reverse_shell,
)
from src.utils.models import AnalysisTarget, Finding
from src.utils.scoring_engine import with_evaluated_risk

# Target paths for rc.local execution
RC_LOCAL_PATHS: list[str] = [
    "/etc/rc.local",
    "/etc/rc.d/rc.local",
]

# Runlevel directories to inspect for SysV symlinks and scripts
RC_DIR_PATTERNS: list[str] = (
    [f"/etc/rc{i}.d/*" for i in range(7)]
    + ["/etc/rcS.d/*"]
    + [f"/etc/rc.d/rc{i}.d/*" for i in range(7)]
    + ["/etc/rc.d/rcS.d/*"]
)

# Standard SysV init.d script directories
INIT_DIR_PATTERNS: list[str] = [
    "/etc/init.d/*",
    "/etc/rc.d/init.d/*",
]

# Regex to detect execution of hidden paths or files
HIDDEN_PATH_RE: re.Pattern[str] = re.compile(
    r"(?:^|[\s\"'=])(?:/(?:[^\s\"';`]+/)*|\./)\.[a-zA-Z0-9_-]+[^\s\"';`]*"
)

# Regex matching clean script termination lines in rc.local
EXIT_ZERO_RE: re.Pattern[str] = re.compile(r"^exit(\s+0)?\s*;?$", re.IGNORECASE)


def extract_base64_payload(text: str) -> tuple[bool, str | None]:
    """Detect and decode base64 encoded strings in commands."""
    if not BASE64_CMD_PATTERN.search(text):
        return False, None
    return True, decode_inline_base64(text)


def extract_active_rc_commands(content: str) -> list[str]:
    """Extract active (non-comment, non-exit 0) commands from rc.local.

    Args:
        content: Raw text content of rc.local script.

    Returns:
        List of active shell command lines executed on boot.
    """
    active_commands: list[str] = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            continue
        if EXIT_ZERO_RE.match(stripped):
            continue
        active_commands.append(stripped)
    return active_commands


def inspect_command_indicators(
    lines: list[str],
) -> tuple[list[str], str | None, list[str]]:
    """Scan shell lines for persistence and malicious execution indicators.

    Args:
        lines: Active command lines from startup script.

    Returns:
        Tuple of (flags, decoded_payload, suspicious_lines).
    """
    flags: list[str] = []
    suspicious_lines: list[str] = []
    decoded_payload: str | None = None

    for line in lines:
        matched = False

        if has_reverse_shell(line):
            flags.append("REVERSE_SHELL_PATTERN")
            matched = True

        if extract_executed_user_home_path(line):
            flags.append("SYSTEM_INIT_POINTS_TO_USER_HOME")
            matched = True

        if extract_executed_temp_path(line):
            flags.append("EXEC_FROM_TMP_OR_DEV_SHM")
            matched = True

        if HIDDEN_PATH_RE.search(line):
            flags.append("HIDDEN_PATH_EXECUTION")
            matched = True

        if has_download_cradle(line):
            flags.append("DOWNLOAD_CRADLE")
            matched = True

        has_b64, dec = extract_base64_payload(line)
        if has_b64:
            flags.append("BASE64_PAYLOAD")
            matched = True
            if dec:
                if decoded_payload is None:
                    decoded_payload = dec
                if has_reverse_shell(dec):
                    flags.append("REVERSE_SHELL_PATTERN")
                if has_download_cradle(dec):
                    flags.append("DOWNLOAD_CRADLE")
                if extract_executed_user_home_path(dec):
                    flags.append("SYSTEM_INIT_POINTS_TO_USER_HOME")
                if extract_executed_temp_path(dec):
                    flags.append("EXEC_FROM_TMP_OR_DEV_SHM")

        if matched:
            suspicious_lines.append(line)

    unique_flags = list(dict.fromkeys(flags))
    return unique_flags, decoded_payload, suspicious_lines


class LinuxInitParser:
    """Parser for Linux init and startup scripts (rc.local, SysV init.d, rc*.d)."""

    def parse(self, target: AnalysisTarget) -> list[Finding]:
        """Parse startup scripts and symlinks on target filesystem.

        Args:
            target: AnalysisTarget representation of disk image or extracted files.

        Returns:
            List of identified persistence findings.
        """
        findings: list[Finding] = []
        seen_rc_paths: set[str] = set()

        # 1. Parse /etc/rc.local and /etc/rc.d/rc.local
        for rc_path in RC_LOCAL_PATHS:
            if not target.exists(rc_path):
                continue

            resolved_link = target.resolve_symlink(rc_path)
            canonical = resolved_link if resolved_link else rc_path
            if canonical in seen_rc_paths:
                continue
            seen_rc_paths.add(canonical)
            seen_rc_paths.add(rc_path)

            raw_content = target.read_text(rc_path)
            if not raw_content:
                continue

            active_cmds = extract_active_rc_commands(raw_content)
            if not active_cmds:
                continue

            flags = ["RC_LOCAL_ACTIVE_COMMANDS"]
            content_flags, dec, sus_lines = inspect_command_indicators(active_cmds)
            flags.extend(content_flags)
            unique_flags = list(dict.fromkeys(flags))

            details: dict[str, Any] = {
                "flags": unique_flags,
                "active_commands": active_cmds,
            }
            if sus_lines:
                details["suspicious_lines"] = sus_lines

            findings.append(
                with_evaluated_risk(
                    Finding(
                        category="rc_local_script",
                        technique_id="T1037.004",
                        path=rc_path,
                        details=details,
                        raw_content=raw_content,
                        decoded_payload=dec,
                    )
                )
            )

        # 2. Check /etc/rc[0-6].d/* and /etc/rcS.d/* symlinks and scripts
        seen_rc_symlinks: set[str] = set()
        seen_rc_physical: set[str] = set()
        for pat in RC_DIR_PATTERNS:
            for entry_path in target.glob(pat):
                if entry_path in seen_rc_symlinks:
                    continue
                seen_rc_symlinks.add(entry_path)

                entry_phys = target.get_physical_path(entry_path)
                if entry_phys is not None:
                    if entry_phys in seen_rc_physical:
                        continue
                    seen_rc_physical.add(entry_phys)

                symlink_dest = target.resolve_symlink(entry_path)
                runlevel = posixpath.basename(posixpath.dirname(entry_path))

                if symlink_dest is not None:
                    # Entry is a valid symlink
                    sym_flags: list[str] = []
                    if symlink_dest.startswith("/home/"):
                        sym_flags.append("SYSTEM_INIT_POINTS_TO_USER_HOME")
                    elif symlink_dest.startswith(
                        ("/tmp/", "/var/tmp/", "/dev/shm/", "/run/shm/")
                    ):
                        sym_flags.append("EXEC_FROM_TMP_OR_DEV_SHM")
                    elif HIDDEN_PATH_RE.search(symlink_dest):
                        sym_flags.append("HIDDEN_PATH_EXECUTION")

                    is_outside_init_d = not symlink_dest.startswith(
                        ("/etc/init.d/", "/etc/rc.d/init.d/")
                    )
                    if sym_flags or is_outside_init_d:
                        raw_content = target.read_text(entry_path) or target.read_text(
                            symlink_dest
                        )
                        dec_payload: str | None = None
                        sus_lines: list[str] = []

                        if raw_content:
                            active_lines = [
                                line.strip()
                                for line in raw_content.splitlines()
                                if line.strip() and not line.strip().startswith("#")
                            ]
                            c_flags, dec_payload, sus_lines = (
                                inspect_command_indicators(active_lines)
                            )
                            sym_flags.extend(c_flags)

                        if not sym_flags:
                            continue

                        unique_flags = list(dict.fromkeys(sym_flags))
                        details_dict: dict[str, Any] = {
                            "flags": unique_flags,
                            "symlink_target": symlink_dest,
                            "runlevel": runlevel,
                        }
                        if sus_lines:
                            details_dict["suspicious_lines"] = sus_lines

                        findings.append(
                            with_evaluated_risk(
                                Finding(
                                    category="sysv_init_script",
                                    technique_id="T1037.004",
                                    path=entry_path,
                                    details=details_dict,
                                    raw_content=raw_content,
                                    decoded_payload=dec_payload,
                                )
                            )
                        )
                else:
                    # Regular script placed directly in rc*.d
                    raw_content = target.read_text(entry_path)
                    if not raw_content:
                        continue

                    active_lines = [
                        line.strip()
                        for line in raw_content.splitlines()
                        if line.strip() and not line.strip().startswith("#")
                    ]
                    c_flags, dec_payload, sus_lines = inspect_command_indicators(
                        active_lines
                    )
                    if c_flags:
                        c_flags.append("SUSPICIOUS_INIT_SCRIPT")
                        unique_flags = list(dict.fromkeys(c_flags))
                        findings.append(
                            with_evaluated_risk(
                                Finding(
                                    category="sysv_init_script",
                                    technique_id="T1037.004",
                                    path=entry_path,
                                    details={
                                        "flags": unique_flags,
                                        "suspicious_lines": sus_lines,
                                        "runlevel": runlevel,
                                        "script_name": posixpath.basename(entry_path),
                                    },
                                    raw_content=raw_content,
                                    decoded_payload=dec_payload,
                                )
                            )
                        )

        # 3. Check /etc/init.d/* scripts
        seen_init_paths: set[str] = set()
        seen_init_physical: set[str] = set()
        for pat in INIT_DIR_PATTERNS:
            for init_path in target.glob(pat):
                if init_path in seen_init_paths:
                    continue
                seen_init_paths.add(init_path)

                init_phys = target.get_physical_path(init_path)
                if init_phys is not None:
                    if init_phys in seen_init_physical:
                        continue
                    seen_init_physical.add(init_phys)

                raw_content = target.read_text(init_path)
                if not raw_content:
                    continue

                active_lines = [
                    line.strip()
                    for line in raw_content.splitlines()
                    if line.strip() and not line.strip().startswith("#")
                ]
                c_flags, dec_payload, sus_lines = inspect_command_indicators(
                    active_lines
                )
                if c_flags:
                    c_flags.append("SUSPICIOUS_INIT_SCRIPT")
                    unique_flags = list(dict.fromkeys(c_flags))
                    findings.append(
                        with_evaluated_risk(
                            Finding(
                                category="sysv_init_script",
                                technique_id="T1037.004",
                                path=init_path,
                                details={
                                    "flags": unique_flags,
                                    "suspicious_lines": sus_lines,
                                    "script_name": posixpath.basename(init_path),
                                },
                                raw_content=raw_content,
                                decoded_payload=dec_payload,
                            )
                        )
                    )

        return findings


def analyze_init(target: AnalysisTarget) -> list[Finding]:
    """Exposed entrypoint to analyze Linux init and startup scripts.

    Args:
        target: AnalysisTarget representation.

    Returns:
        List of persistence findings.
    """
    return LinuxInitParser().parse(target)


__all__ = [
    "LinuxInitParser",
    "analyze_init",
    "extract_active_rc_commands",
    "extract_base64_payload",
    "inspect_command_indicators",
]
