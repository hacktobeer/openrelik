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
"""Linux XDG Desktop Autostart (*.desktop) parser and security analyzer."""

from __future__ import annotations

import re
import shlex
from typing import Any

from src.utils.linux_heuristics import (
    BASE64_CMD_PATTERN,
    decode_inline_base64,
    extract_executed_temp_path,
    extract_executed_user_home_path,
    extract_user_from_path,
    has_download_cradle,
    has_hidden_path,
    has_obfuscated_command,
    has_reverse_shell,
)
from src.utils.models import (
    AnalysisTarget,
    Finding,
    normalize_virtual_path,
)
from src.utils.scoring_engine import with_evaluated_risk

AUTOSTART_GLOBS: list[str] = [
    "/etc/xdg/autostart/*.desktop",
    "/usr/share/autostart/*.desktop",
    "/home/*/.config/autostart/*.desktop",
    "/root/.config/autostart/*.desktop",
]

# Suspicious shell execution (-c invocation)
SHELL_EXEC_PATTERN: re.Pattern[str] = re.compile(
    r"(?:^|[\s/\"'])(?:(?:/bin/|/usr/bin/)?(?:ba|z|da)?sh)\s+-c\b"
)


def _parse_bool(val: str | None) -> bool | None:
    """Parse a desktop entry boolean string into a bool or None.

    Args:
        val: Raw string value from desktop entry.

    Returns:
        Boolean value, or None if val is None.
    """
    if val is None:
        return None
    return val.strip().lower() in ("true", "1", "yes")


def parse_desktop_entry(content: str) -> dict[str, str]:
    """Parse FreeDesktop .desktop file returning keys from [Desktop Entry] section.

    Args:
        content: Raw text content of the .desktop file.

    Returns:
        Dictionary mapping field names to raw string values.
    """
    fields: dict[str, str] = {}
    current_section: str | None = None

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        if line.startswith("[") and line.endswith("]"):
            current_section = line[1:-1].strip()
            continue

        is_desktop_section = (
            current_section is None or current_section.lower() == "desktop entry"
        )
        if is_desktop_section and "=" in line:
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            if key not in fields:
                fields[key] = val

    return fields


def _get_field(fields: dict[str, str], target_key: str) -> str | None:
    """Retrieve case-insensitive field value from parsed fields dictionary.

    Args:
        fields: Parsed key-value dictionary.
        target_key: Target key name to look up.

    Returns:
        String value if key exists, or None.
    """
    target_lower = target_key.lower()
    for k, v in fields.items():
        if k.lower() == target_lower:
            return v
    return None


def _is_system_autostart(path: str) -> bool:
    """Check if autostart file is located in a system-wide directory.

    Args:
        path: Virtual path of the desktop file.

    Returns:
        True if the path starts with system configuration prefixes, False otherwise.
    """
    norm = normalize_virtual_path(path)
    return norm.startswith(("/etc/xdg/autostart", "/usr/share/autostart"))


def _is_user_autostart(path: str) -> bool:
    """Check if autostart file is located in a user-specific autostart directory.

    Args:
        path: Virtual path of the desktop file.

    Returns:
        True if the path resides under /home/* or /root/*, False otherwise.
    """
    norm = normalize_virtual_path(path)
    return norm.startswith(("/home/", "/root/"))


def _extract_target_binary(exec_str: str) -> str:
    """Extract primary target binary or script from an Exec command line.

    Args:
        exec_str: Exec command line string from .desktop entry.

    Returns:
        Path or command token of the primary executable target.
    """
    if not exec_str:
        return ""
    try:
        tokens = shlex.split(exec_str)
    except ValueError:
        tokens = exec_str.split()

    if not tokens:
        return ""

    # Strip environment variable assignments (e.g. env VAR=val binary)
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "env":
            idx += 1
            continue
        if "=" in tok and not tok.startswith("/"):
            idx += 1
            continue
        break

    if idx >= len(tokens):
        return tokens[0]

    primary = tokens[idx]
    # If primary is an interpreter, check if the second token is a script path
    interpreters = {
        "sh",
        "/bin/sh",
        "bash",
        "/bin/bash",
        "python",
        "python3",
        "/usr/bin/python3",
        "perl",
        "/usr/bin/perl",
        "ruby",
        "/usr/bin/ruby",
    }
    if primary in interpreters and len(tokens) > idx + 1 and tokens[idx + 1] != "-c":
        # Likely script file argument: python /path/to/script.py
        return tokens[idx + 1]
    return primary


def analyze_autostart(target: AnalysisTarget) -> list[Finding]:
    """Scan and parse Linux XDG autostart entries on an AnalysisTarget.

    Args:
        target: Target filesystem or artifact collection.

    Returns:
        List of Finding objects identified from autostart .desktop entries.
    """
    matched_paths: set[str] = set()

    for pattern in AUTOSTART_GLOBS:
        for p in target.glob(pattern):
            matched_paths.add(p)

    findings: list[Finding] = []

    for vpath in sorted(matched_paths):
        raw_content = target.read_text(vpath)
        if raw_content is None:
            continue

        entry_fields = parse_desktop_entry(raw_content)

        name = _get_field(entry_fields, "Name")
        exec_val = _get_field(entry_fields, "Exec") or ""
        try_exec_val = _get_field(entry_fields, "TryExec") or ""
        type_val = _get_field(entry_fields, "Type")
        hidden_val = _get_field(entry_fields, "Hidden")
        no_display_val = _get_field(entry_fields, "NoDisplay")
        autostart_enabled_val = _get_field(entry_fields, "X-GNOME-Autostart-enabled")

        flags: list[str] = []
        is_sys = _is_system_autostart(vpath)
        is_usr = _is_user_autostart(vpath)

        if is_usr:
            flags.append("USER_XDG_AUTOSTART")

        target_binary_path = _extract_target_binary(exec_val)

        # Cross-boundary check: system-wide autostart executing from /home/<user>/*
        if is_sys and any(
            extract_executed_user_home_path(part)
            for part in (exec_val, try_exec_val, target_binary_path)
            if part
        ):
            flags.append("SYSTEM_AUTOSTART_POINTS_TO_USER_HOME")
            flags.append("NON_ROOT_USER_PATH")

        # Execution from temporary or dev/shm directories
        if any(
            extract_executed_temp_path(part)
            for part in (exec_val, try_exec_val, target_binary_path)
            if part
        ):
            flags.append("EXEC_FROM_TMP_OR_DEV_SHM")

        # Hidden path execution
        if has_hidden_path(exec_val) or has_hidden_path(target_binary_path):
            flags.append("HIDDEN_PATH_EXECUTION")

        # Suspicious shell execution: sh -c or bash -c
        if SHELL_EXEC_PATTERN.search(exec_val):
            flags.append("SUSPICIOUS_SHELL_EXECUTION")

        # Reverse shell detection in exec line
        if has_reverse_shell(exec_val):
            flags.append("REVERSE_SHELL_PATTERN")

        # Download cradle detection in exec line
        if has_download_cradle(exec_val):
            flags.append("DOWNLOAD_CRADLE")

        # Base64 payload detection and decoding (gated on decoder invocation)
        decoded_payload: str | None = None
        if BASE64_CMD_PATTERN.search(exec_val):
            flags.append("BASE64_PAYLOAD")
            flags.append("OBFUSCATED_COMMAND")
            decoded_payload = decode_inline_base64(exec_val)

        if has_obfuscated_command(exec_val) and "OBFUSCATED_COMMAND" not in flags:
            flags.append("OBFUSCATED_COMMAND")

        # Inspect decoded payload for nested threats
        if decoded_payload:
            if (
                has_reverse_shell(decoded_payload)
                and "REVERSE_SHELL_PATTERN" not in flags
            ):
                flags.append("REVERSE_SHELL_PATTERN")
            if has_download_cradle(decoded_payload) and "DOWNLOAD_CRADLE" not in flags:
                flags.append("DOWNLOAD_CRADLE")
            if (
                extract_executed_temp_path(decoded_payload)
                and "EXEC_FROM_TMP_OR_DEV_SHM" not in flags
            ):
                flags.append("EXEC_FROM_TMP_OR_DEV_SHM")
            if is_sys and extract_executed_user_home_path(decoded_payload):
                flags.append("SYSTEM_AUTOSTART_POINTS_TO_USER_HOME")
                flags.append("NON_ROOT_USER_PATH")

        # Deduplicate flags preserving order
        dedup_flags: list[str] = list(dict.fromkeys(flags))

        details: dict[str, Any] = {
            "name": name,
            "exec": exec_val,
            "try_exec": try_exec_val or None,
            "type": type_val,
            "hidden": _parse_bool(hidden_val),
            "no_display": _parse_bool(no_display_val),
            "autostart_enabled": _parse_bool(autostart_enabled_val),
            "target_binary_path": target_binary_path,
            "flags": dedup_flags,
        }

        user = extract_user_from_path(vpath)
        if user:
            details["user"] = user

        if decoded_payload:
            details["decoded_payload"] = decoded_payload

        findings.append(
            with_evaluated_risk(
                Finding(
                    category="xdg_autostart",
                    technique_id="T1547.013",
                    path=vpath,
                    details=details,
                    raw_content=raw_content,
                    decoded_payload=decoded_payload,
                )
            )
        )

    return findings


__all__ = ["analyze_autostart"]
