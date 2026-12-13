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
"""Linux Shell Profile & RC Injection Scanner (T1546.004).

Scans system-wide and user shell profile scripts for backdoor injections,
obfuscated base64 payloads, reverse shells, prompt command tampering,
suspicious aliases, download cradles, and cross-boundary execution hooks.
"""

from __future__ import annotations

import re
from typing import Any

from src.utils.linux_heuristics import (
    BASE64_CMD_PATTERN,
    decode_inline_base64,
    extract_executed_temp_path,
    extract_executed_user_home_path,
    has_download_cradle,
    has_obfuscated_command,
    has_reverse_shell,
)
from src.utils.linux_heuristics import (
    extract_user_from_path as _extract_path_user,
)
from src.utils.models import AnalysisTarget, Finding, normalize_virtual_path
from src.utils.scoring_engine import with_evaluated_risk

# Target profile paths and globs
SYSTEM_PROFILE_PATHS: list[str] = [
    "/etc/profile",
    "/etc/bash.bashrc",
    "/etc/bashrc",
    "/etc/zsh/zshrc",
]

SYSTEM_PROFILE_GLOBS: list[str] = [
    "/etc/profile.d/*",
    "/etc/zsh/*",
]

ROOT_PROFILE_PATHS: list[str] = [
    "/root/.bashrc",
    "/root/.bash_profile",
    "/root/.profile",
    "/root/.zshrc",
    "/root/.bash_logout",
]

USER_PROFILE_GLOBS: list[str] = [
    "/home/*/.bashrc",
    "/home/*/.bash_profile",
    "/home/*/.profile",
    "/home/*/.zshrc",
    "/home/*/.bash_logout",
]

# Standard benign dotfiles that are commonly sourced in profiles
ALLOWED_SOURCED_DOTFILES: set[str] = {
    ".bashrc",
    ".bash_profile",
    ".profile",
    ".zshrc",
    ".bash_aliases",
    ".bash_login",
    ".bash_logout",
    ".bash_completion",
    ".dircolors",
    ".bash_history",
}

# Regex patterns for detection
PROMPT_COMMAND_RE = re.compile(
    r"""(?:\bexport\s+)?\bPROMPT_COMMAND\s*[\+]?=""",
)

CD_TMP_RE = re.compile(
    r"""cd\s+/(?:tmp|var/tmp|dev/shm|run/shm)\s*(?:&&|;)\s*(?:\./|[^\s'";]+)""",
    re.IGNORECASE,
)

SUSPICIOUS_ALIAS_RE = re.compile(
    r"""\balias\s+(?:sudo|ssh|su|passwd|scp|sftp|pkexec)\s*=""",
)

SUSPICIOUS_FUNCTION_RE = re.compile(
    r"""(?:^|\s)(?:function\s+)?(?:sudo|ssh|su|passwd|pkexec)\s*\(\)\s*\{"""
    r"""|\bfunction\s+(?:sudo|ssh|su|passwd|pkexec)\b""",
)

LD_PRELOAD_RE = re.compile(
    r"""(?:\bexport\s+)?\bLD_PRELOAD\s*=""",
)

HIDDEN_EXEC_PATH_RE = re.compile(
    r"""(?:^|;|&&|\|\||\||\(|(?:\b(?:bash|sh|zsh|dash|python\d*|perl|ruby|exec|nohup|source)|\.)\s)\s*['"]?([~./][^\s'";]*|/[^\s'";]+)""",
    re.IGNORECASE,
)


def is_hidden_path_execution(line: str) -> bool:
    """Detect if the command executes a hidden binary or a file within a hidden directory.

    Args:
        line: Command line string to test.

    Returns:
        True if the line executes from a hidden file or directory, False otherwise.
    """
    for m in HIDDEN_EXEC_PATH_RE.finditer(line):
        token = m.group(1).strip()
        if token in (".", "..", "/"):
            continue
        parts = [p for p in token.replace("\\", "/").split("/") if p and p != "."]
        for idx, part in enumerate(parts):
            if part.startswith(".") and part != "..":
                # Sourcing known standard dotfiles (e.g. .bashrc, .bash_aliases) is normal
                if idx == len(parts) - 1 and part in ALLOWED_SOURCED_DOTFILES:
                    continue
                return True
    return False


def extract_user_from_path(virtual_path: str) -> str:
    """Extract the associated username from the virtual path of a profile file."""
    return _extract_path_user(virtual_path) or "root"


def is_system_profile_path(virtual_path: str) -> bool:
    """Check if the given path represents a global/system-wide shell profile.

    Args:
        virtual_path: Virtual path of the file.

    Returns:
        True if the path is a global shell profile, False otherwise.
    """
    norm = normalize_virtual_path(virtual_path)
    return norm.startswith(("/etc/profile", "/etc/zsh/")) or norm in (
        "/etc/bash.bashrc",
        "/etc/bashrc",
    )


def analyze_shell_profiles(target: AnalysisTarget) -> list[Finding]:
    """Scan system-wide and user shell profiles for persistence artifacts and injection hooks.

    Args:
        target: Target AnalysisTarget providing filesystem access.

    Returns:
        List of Finding instances representing detected persistence mechanisms.
    """
    candidate_paths: list[str] = []

    # 1. Exact paths
    for p in SYSTEM_PROFILE_PATHS + ROOT_PROFILE_PATHS:
        if target.exists(p):
            candidate_paths.append(normalize_virtual_path(p))

    # 2. Glob matches
    for g in SYSTEM_PROFILE_GLOBS + USER_PROFILE_GLOBS:
        matched = target.glob(g)
        for m in matched:
            candidate_paths.append(normalize_virtual_path(m))

    # Deduplicate while preserving order
    seen_paths: set[str] = set()
    unique_paths: list[str] = []
    for p in candidate_paths:
        if p not in seen_paths:
            seen_paths.add(p)
            unique_paths.append(p)

    findings: list[Finding] = []

    for vpath in unique_paths:
        content = target.read_text(vpath)
        if content is None:
            continue

        user = extract_user_from_path(vpath)
        is_system = is_system_profile_path(vpath)

        for line_num, raw_line in enumerate(content.splitlines(), start=1):
            line = raw_line.strip()
            # Ignore empty lines and pure comments
            if not line or line.startswith("#"):
                continue

            flags: list[str] = []
            decoded_payload: str | None = None

            # 1. Base64 execution pipelines
            if BASE64_CMD_PATTERN.search(line):
                decoded_payload = decode_inline_base64(line)
                flags.append("OBFUSCATED_COMMAND")
                flags.append("BASE64_PAYLOAD")
                if decoded_payload:
                    if has_reverse_shell(decoded_payload):
                        flags.append("REVERSE_SHELL_PATTERN")
                    if has_download_cradle(decoded_payload):
                        flags.append("DOWNLOAD_CRADLE")
            elif has_obfuscated_command(line):
                flags.append("OBFUSCATED_COMMAND")

            # 2. PROMPT_COMMAND tampering
            if PROMPT_COMMAND_RE.search(line):
                flags.append("PROMPT_COMMAND_HOOK")

            # 3. Reverse shell patterns
            if has_reverse_shell(line):
                flags.append("REVERSE_SHELL_PATTERN")

            # 4. Download cradles
            if has_download_cradle(line):
                flags.append("DOWNLOAD_CRADLE")

            # 5. Execution from /tmp or /dev/shm
            if (
                extract_executed_temp_path(line)
                or CD_TMP_RE.search(line)
                or (decoded_payload and extract_executed_temp_path(decoded_payload))
            ):
                flags.append("EXEC_FROM_TMP_OR_DEV_SHM")

            # 6. Hidden path execution
            if is_hidden_path_execution(line):
                flags.append("HIDDEN_PATH_EXECUTION")

            # 7. Suspicious alias or function / LD_PRELOAD
            if (
                SUSPICIOUS_ALIAS_RE.search(line)
                or SUSPICIOUS_FUNCTION_RE.search(line)
                or LD_PRELOAD_RE.search(line)
            ):
                flags.append("SUSPICIOUS_ALIAS_OR_FUNCTION")

            # 8. System profile pointing to user home directory
            if is_system and (
                extract_executed_user_home_path(line)
                or (
                    decoded_payload and extract_executed_user_home_path(decoded_payload)
                )
            ):
                flags.append("SYSTEM_PROFILE_POINTS_TO_USER_HOME")

            if not flags:
                continue

            # Deduplicate flags preserving order
            unique_flags: list[str] = []
            seen_f: set[str] = set()
            for f in flags:
                if f not in seen_f:
                    seen_f.add(f)
                    unique_flags.append(f)

            details: dict[str, Any] = {
                "user": user,
                "line_number": line_num,
                "flags": unique_flags,
            }

            finding = with_evaluated_risk(
                Finding(
                    category="shell_rc_injection",
                    technique_id="T1546.004",
                    path=vpath,
                    details=details,
                    raw_content=line,
                    decoded_payload=decoded_payload,
                )
            )
            findings.append(finding)

    return findings


__all__ = [
    "ALLOWED_SOURCED_DOTFILES",
    "analyze_shell_profiles",
    "extract_user_from_path",
    "is_hidden_path_execution",
    "is_system_profile_path",
]
