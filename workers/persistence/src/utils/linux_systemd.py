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
"""Linux Systemd persistence parser and threat analyzer (MITRE ATT&CK T1543.002)."""

from __future__ import annotations

import posixpath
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
from src.utils.models import AnalysisTarget, Finding
from src.utils.scoring_engine import with_evaluated_risk

TECHNIQUE_ID: str = "T1543.002"

# System-level unit directories
SYSTEM_UNIT_PREFIXES: tuple[str, ...] = (
    "/etc/systemd/system",
    "/lib/systemd/system",
    "/usr/lib/systemd/system",
)

# Standard directories scanned for systemd units
SCAN_PATTERNS: list[str] = [
    "/etc/systemd/system/*",
    "/etc/systemd/system/*/*",
    "/lib/systemd/system/*",
    "/lib/systemd/system/*/*",
    "/usr/lib/systemd/system/*",
    "/usr/lib/systemd/system/*/*",
    "/home/*/.config/systemd/user/*",
    "/home/*/.config/systemd/user/*/*",
    "/home/*/.local/share/systemd/user/*",
    "/home/*/.local/share/systemd/user/*/*",
    "/root/.config/systemd/user/*",
    "/root/.config/systemd/user/*/*",
    "/root/.local/share/systemd/user/*",
    "/root/.local/share/systemd/user/*/*",
]

TMP_DEV_SHM_PREFIXES: tuple[str, ...] = (
    "/tmp/",
    "/var/tmp/",
    "/dev/shm/",
    "/run/shm/",
)

INTERPRETER_NAMES: set[str] = {
    "sh",
    "bash",
    "zsh",
    "dash",
    "python",
    "python2",
    "python3",
    "perl",
    "ruby",
    "lua",
    "php",
    "env",
}


def parse_systemd_ini(content: str) -> dict[str, dict[str, list[str]]]:
    """Parse systemd unit file content into sections and key-value lists.

    Handles line continuations with trailing backslashes, comment lines (# and ;),
    and preserves multiple entries for the same key.

    Args:
        content: Raw text content of the systemd unit file.

    Returns:
        Dictionary mapping section names to dictionaries of directive keys and value lists.
    """
    sections: dict[str, dict[str, list[str]]] = {}
    current_section: str | None = None

    raw_lines = content.splitlines()
    joined_lines: list[str] = []
    accum = ""

    for line in raw_lines:
        line_stripped_r = line.rstrip()
        if accum:
            if line_stripped_r.endswith("\\"):
                accum += " " + line_stripped_r[:-1].strip()
            else:
                accum += " " + line_stripped_r.strip()
                joined_lines.append(accum)
                accum = ""
        else:
            if line_stripped_r.endswith("\\"):
                accum = line_stripped_r[:-1].strip()
            else:
                joined_lines.append(line)
    if accum:
        joined_lines.append(accum)

    for line in joined_lines:
        clean = line.strip()
        if not clean or clean.startswith(("#", ";")):
            continue

        if clean.startswith("[") and clean.endswith("]"):
            current_section = clean[1:-1].strip()
            if current_section not in sections:
                sections[current_section] = {}
            continue

        if "=" in clean and current_section:
            key, val = clean.split("=", 1)
            key = key.strip()
            val = val.strip()
            if key not in sections[current_section]:
                sections[current_section][key] = []
            sections[current_section][key].append(val)

    return sections


def _get_first(section: dict[str, list[str]], key: str) -> str | None:
    """Retrieve the first value for key in section ignoring case.

    Args:
        section: Section dictionary mapping directive names to lists of values.
        key: Directive name to look up.

    Returns:
        First value for directive if present, or None.
    """
    for k, v in section.items():
        if k.lower() == key.lower() and v:
            return v[0]
    return None


def _get_all(section: dict[str, list[str]], key: str) -> list[str]:
    """Retrieve all values for key in section ignoring case.

    Args:
        section: Section dictionary mapping directive names to lists of values.
        key: Directive name to look up.

    Returns:
        List of all values matching key.
    """
    result: list[str] = []
    for k, v in section.items():
        if k.lower() == key.lower():
            result.extend(v)
    return result


def extract_binary_and_script(exec_cmd: str) -> tuple[str, str | None]:
    """Extract binary executable path and optional target script from an Exec* command line.

    Args:
        exec_cmd: Command line string from ExecStart or related directive.

    Returns:
        Tuple of (binary_executable_path, target_script_path_or_none).
    """
    clean = exec_cmd.strip()
    while clean and clean[0] in ("@", "-", "+", "!"):
        clean = clean[1:].lstrip()

    try:
        tokens = shlex.split(clean)
    except ValueError:
        tokens = clean.split()

    if not tokens:
        return ("", None)

    binary = tokens[0]
    script: str | None = None
    bin_name = posixpath.basename(binary)

    if bin_name in INTERPRETER_NAMES and len(tokens) > 1:
        for t in tokens[1:]:
            if t in ("-c", "-e", "-r") or (
                t.startswith("-") and not t.startswith("--") and t.endswith(("c", "e"))
            ):
                break
            if t.startswith(("-", "+")):
                continue
            if "/" in t or t.endswith((".sh", ".py", ".pl", ".rb", ".bin")):
                script = t
                break

    return (binary, script)


def _extract_user_from_path(path: str) -> str | None:
    """Extract username from user unit path or user home directory path."""
    user = extract_user_from_path(path)
    if user:
        return user
    clean = path.replace("\\", "/")
    if clean.startswith("~"):
        user_part = clean[1:].split("/")[0]
        return user_part if user_part else None
    return None


def _check_suspicious_indicators(
    path: str,
    all_exec_cmds: list[str],
    is_system_unit: bool,
    is_user_unit: bool,
    unit_user: str | None,
    lingering_users: set[str],
    target: AnalysisTarget,
    symlink_target: str | None = None,
) -> tuple[list[str], str | None, str | None, str | None]:
    """Inspect unit properties and commands for suspicious indicators.

    Args:
        path: Virtual path of the unit file.
        all_exec_cmds: All executable commands defined in the unit.
        is_system_unit: Whether the unit is system-level.
        is_user_unit: Whether the unit is user-level.
        unit_user: Target user associated with the unit.
        lingering_users: Set of usernames with systemd linger enabled.
        target: Forensic analysis target.
        symlink_target: Resolved virtual target if the unit file is a symlink.

    Returns:
        Tuple of (flags, target_binary_path, target_binary_owner, decoded_payload).
    """
    flags: list[str] = []
    decoded_payload: str | None = None
    target_binary_path: str | None = None
    target_binary_owner: str | None = None

    if symlink_target:
        if is_system_unit and symlink_target.startswith("/home/"):
            target_binary_owner = _extract_user_from_path(symlink_target) or "unknown"
            target_binary_path = symlink_target
            flags.append("SYSTEM_SERVICE_POINTS_TO_USER_HOME")
            flags.append("NON_ROOT_USER_PATH")
        if symlink_target.startswith(TMP_DEV_SHM_PREFIXES):
            flags.append("EXEC_FROM_TMP_OR_DEV_SHM")
            if not target_binary_path:
                target_binary_path = symlink_target
        if has_hidden_path(symlink_target, ignore_names={".config"}):
            flags.append("HIDDEN_PATH_EXECUTION")

    # Check user unit & linger
    if is_user_unit:
        flags.append("USER_SYSTEMD_UNIT")
        if unit_user and (
            unit_user in lingering_users
            or target.exists(f"/var/lib/systemd/linger/{unit_user}")
        ):
            flags.append("USER_LINGER_ENABLED")

    for cmd in all_exec_cmds:
        binary, script = extract_binary_and_script(cmd)
        candidate_target = script if script else binary

        if not target_binary_path and candidate_target:
            target_binary_path = candidate_target

        effective_path = candidate_target or binary

        # Cross-boundary check: system service pointing to user home
        if is_system_unit and effective_path:
            norm_eff = (
                effective_path
                if effective_path.startswith("~")
                else posixpath.normpath(effective_path)
            )
            if norm_eff.startswith(("/home/", "~")):
                owner = _extract_user_from_path(norm_eff)
                target_binary_owner = owner or "unknown"
                target_binary_path = norm_eff
                flags.append("SYSTEM_SERVICE_POINTS_TO_USER_HOME")
                flags.append("NON_ROOT_USER_PATH")

        # Execution from temporary or shared memory directories
        if (
            any(
                t.startswith(TMP_DEV_SHM_PREFIXES)
                for t in (binary, script, effective_path)
                if t
            )
            or extract_executed_temp_path(cmd) is not None
        ):
            flags.append("EXEC_FROM_TMP_OR_DEV_SHM")
            if not target_binary_path:
                target_binary_path = effective_path

        # Hidden path execution
        if (
            (
                effective_path
                and has_hidden_path(effective_path, ignore_names={".config"})
            )
            or has_hidden_path(binary, ignore_names={".config"})
            or posixpath.basename(path).startswith(".")
        ):
            flags.append("HIDDEN_PATH_EXECUTION")

        # Shell execution checks
        if (
            re.search(
                r"\b(?:bash|sh|zsh|dash)\s+-(?:[a-zA-Z]*[ci])\b",
                cmd,
            )
            or re.search(r"\b(?:python|python2|python3)\s+-c\b", cmd)
            or re.search(r"\bperl\s+-e\b", cmd)
            or re.search(r"\bruby\s+-e\b", cmd)
            or re.search(r"\bphp\s+-r\b", cmd)
            or re.search(r"\b(?:curl|wget)\b", cmd)
            or re.search(r"\b(?:nc|ncat|netcat|socat)\b", cmd)
        ):
            flags.append("SUSPICIOUS_SHELL_EXECUTION")

        # Reverse shell & download cradle detection
        if has_reverse_shell(cmd) or ("socket.socket" in cmd and "connect" in cmd):
            flags.append("REVERSE_SHELL_PATTERN")
        if has_download_cradle(cmd):
            flags.append("DOWNLOAD_CRADLE")

        # Base64 payload detection & decoding (gated on decoder invocation)
        if BASE64_CMD_PATTERN.search(cmd):
            flags.append("BASE64_PAYLOAD")
            dec = decode_inline_base64(cmd)
            if dec:
                if not decoded_payload:
                    decoded_payload = dec
                if has_reverse_shell(dec):
                    flags.append("REVERSE_SHELL_PATTERN")
                if has_download_cradle(dec):
                    flags.append("DOWNLOAD_CRADLE")
                dec_tmp = extract_executed_temp_path(dec)
                if dec_tmp and "EXEC_FROM_TMP_OR_DEV_SHM" not in flags:
                    flags.append("EXEC_FROM_TMP_OR_DEV_SHM")
                if is_system_unit:
                    dec_home = extract_executed_user_home_path(dec)
                    if dec_home:
                        target_binary_path, target_binary_owner = dec_home
                        flags.append("SYSTEM_SERVICE_POINTS_TO_USER_HOME")
                        flags.append("NON_ROOT_USER_PATH")

        # Obfuscated command detection
        if "BASE64_PAYLOAD" in flags or has_obfuscated_command(cmd):
            flags.append("OBFUSCATED_COMMAND")

    deduped_flags = list(dict.fromkeys(flags))
    return (
        deduped_flags,
        target_binary_path,
        target_binary_owner,
        decoded_payload,
    )


def _determine_category(
    path: str,
    flags: list[str],
    is_user_unit: bool,
) -> str:
    """Determine finding category based on flags and unit type.

    Args:
        path: Virtual path of the unit file.
        flags: Heuristic indicator flags.
        is_user_unit: Whether the unit is a user-level service.

    Returns:
        Category name string.
    """
    if "SYSTEM_SERVICE_POINTS_TO_USER_HOME" in flags:
        return "cross_boundary_systemd"
    if path.endswith(".timer"):
        return "systemd_timer"
    if is_user_unit or "USER_SYSTEMD_UNIT" in flags:
        return "user_systemd_service"
    return "systemd_service"


def analyze_unit_file(
    target: AnalysisTarget,
    path: str,
    lingering_users: set[str],
) -> Finding | None:
    """Parse and analyze a single systemd unit file.

    Args:
        target: Forensic analysis target.
        path: Virtual path of the systemd unit file.
        lingering_users: Set of usernames with lingering sessions enabled.

    Returns:
        Finding object if the unit file is parsed, or None if unreadable or empty.
    """
    symlink_target = target.resolve_symlink(path)
    if symlink_target == "/dev/null":
        return None
    content = target.read_text(path)
    if content is None or not content.strip():
        if not symlink_target or not (
            symlink_target.startswith(TMP_DEV_SHM_PREFIXES)
            or symlink_target.startswith("/home/")
            or has_hidden_path(symlink_target, ignore_names={".config"})
        ):
            return None
        content = ""

    sections = parse_systemd_ini(content)
    unit_sec = sections.get("Unit", {})
    service_sec = sections.get("Service", {})
    timer_sec = sections.get("Timer", {})

    is_system_unit = path.startswith(SYSTEM_UNIT_PREFIXES)
    is_user_unit = (
        ("/.config/systemd/user" in path)
        or ("/.local/share/systemd/user" in path)
        or ("/systemd/user/" in path)
        or (path.startswith("/home/") and "/systemd/" in path)
    )

    user_from_path = _extract_user_from_path(path) if is_user_unit else None

    # Extract parsed directives
    exec_starts = _get_all(service_sec, "ExecStart")
    exec_start_pres = _get_all(service_sec, "ExecStartPre")
    exec_start_posts = _get_all(service_sec, "ExecStartPost")
    exec_stops = _get_all(service_sec, "ExecStop")
    exec_reloads = _get_all(service_sec, "ExecReload")
    condition_path = _get_first(unit_sec, "ConditionPathExists") or _get_first(
        service_sec, "ConditionPathExists"
    )
    user_directive = _get_first(service_sec, "User")
    working_dir = _get_first(service_sec, "WorkingDirectory")
    on_boot_sec = _get_first(timer_sec, "OnBootSec")
    on_unit_active_sec = _get_first(timer_sec, "OnUnitActiveSec")
    on_calendar = _get_first(timer_sec, "OnCalendar")
    timer_unit = _get_first(timer_sec, "Unit")

    all_execs: list[str] = []
    all_execs.extend(exec_starts)
    all_execs.extend(exec_start_pres)
    all_execs.extend(exec_start_posts)
    all_execs.extend(exec_stops)
    all_execs.extend(exec_reloads)

    # Unit user for linger evaluation
    eval_user = user_from_path or user_directive

    (
        flags,
        target_bin_path,
        target_bin_owner,
        decoded_payload,
    ) = _check_suspicious_indicators(
        path=path,
        all_exec_cmds=all_execs,
        is_system_unit=is_system_unit,
        is_user_unit=is_user_unit,
        unit_user=eval_user,
        lingering_users=lingering_users,
        target=target,
        symlink_target=symlink_target,
    )

    category = _determine_category(path, flags, is_user_unit)

    service_name = posixpath.basename(path)
    primary_exec_start = exec_starts[-1] if exec_starts else None

    details: dict[str, Any] = {
        "service_name": service_name,
        "flags": flags,
    }

    if is_system_unit:
        details["system_config_path"] = path
    if symlink_target is not None:
        details["symlink_target"] = symlink_target

    if primary_exec_start is not None:
        details["exec_start"] = primary_exec_start
    if exec_start_pres:
        details["exec_start_pre"] = (
            exec_start_pres[0] if len(exec_start_pres) == 1 else exec_start_pres
        )
    if exec_start_posts:
        details["exec_start_post"] = (
            exec_start_posts[0] if len(exec_start_posts) == 1 else exec_start_posts
        )
    if exec_stops:
        details["exec_stop"] = exec_stops[-1] if len(exec_stops) == 1 else exec_stops
    if exec_reloads:
        details["exec_reload"] = (
            exec_reloads[-1] if len(exec_reloads) == 1 else exec_reloads
        )
    if condition_path is not None:
        details["condition_path_exists"] = condition_path

    if user_directive is not None:
        details["user"] = user_directive
    elif user_from_path is not None:
        details["user"] = user_from_path

    if working_dir is not None:
        details["working_directory"] = working_dir
    if on_boot_sec is not None:
        details["on_boot_sec"] = on_boot_sec
    if on_unit_active_sec is not None:
        details["on_unit_active_sec"] = on_unit_active_sec
    if on_calendar is not None:
        details["on_calendar"] = on_calendar
    if timer_unit is not None:
        details["unit"] = timer_unit

    if target_bin_path is not None:
        details["target_binary_path"] = target_bin_path
    if target_bin_owner is not None:
        details["target_binary_owner"] = target_bin_owner

    if "USER_LINGER_ENABLED" in flags:
        details["linger_enabled"] = True

    if decoded_payload is not None:
        details["decoded_payload"] = decoded_payload

    return with_evaluated_risk(
        Finding(
            id="",
            category=category,
            technique_id=TECHNIQUE_ID,
            path=path,
            details=details,
            raw_content=content if content else f"symlink -> {symlink_target}",
            decoded_payload=decoded_payload,
        )
    )


def analyze_systemd(target: AnalysisTarget) -> list[Finding]:
    """Scan and analyze system and user systemd units on the target filesystem.

    Args:
        target: Forensic analysis target (mounted image or artifact collection).

    Returns:
        List of Finding objects discovered across system and user unit directories.
    """
    discovered_paths: set[str] = set()

    for pattern in SCAN_PATTERNS:
        for matched in target.glob(pattern):
            if matched.endswith((".service", ".timer")):
                discovered_paths.add(matched)

    # Include any .service or .timer paths explicitly registered in virtual_paths
    if target.virtual_paths:
        for vpath in target.virtual_paths:
            if vpath.endswith((".service", ".timer")):
                discovered_paths.add(vpath)

    # Discover users with linger enabled
    lingering_users: set[str] = set()
    for linger_path in target.glob("/var/lib/systemd/linger/*"):
        user = posixpath.basename(linger_path)
        if user and not user.startswith("."):
            lingering_users.add(user)

    def _unit_priority(unit_path: str) -> tuple[int, str]:
        if unit_path.startswith("/etc/systemd/system/"):
            is_wants = ".wants/" in unit_path or ".requires/" in unit_path
            return (1 if is_wants else 0, unit_path)
        if unit_path.startswith("/lib/systemd/system/"):
            return (2, unit_path)
        if unit_path.startswith("/usr/lib/systemd/system/"):
            return (3, unit_path)
        return (4, unit_path)

    seen_physical: set[str] = set()
    findings: list[Finding] = []
    for path in sorted(discovered_paths, key=_unit_priority):
        phys = target.get_physical_path(path)
        if phys is not None:
            if phys in seen_physical:
                continue
            seen_physical.add(phys)
        finding = analyze_unit_file(target, path, lingering_users)
        if finding is not None:
            findings.append(finding)

    return findings


__all__ = [
    "analyze_systemd",
    "analyze_unit_file",
    "extract_binary_and_script",
    "parse_systemd_ini",
]
