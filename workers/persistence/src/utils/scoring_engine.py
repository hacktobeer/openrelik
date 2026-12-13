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
"""Forensic risk scoring, ranking, and deduplication engine."""

from __future__ import annotations

import json
import posixpath
from typing import Any

from src.utils.linux_heuristics import extract_executed_temp_path
from src.utils.models import Finding, RiskLevel

CRITICAL_FLAGS: set[str] = {
    "SYSTEM_SERVICE_POINTS_TO_USER_HOME",
    "SYSTEM_CRON_POINTS_TO_USER_HOME",
    "SYSTEM_INIT_POINTS_TO_USER_HOME",
    "SYSTEM_PAM_POINTS_TO_USER_HOME",
    "SYSTEM_SUDOERS_POINTS_TO_USER_HOME",
    "SYSTEM_PROFILE_POINTS_TO_USER_HOME",
    "SYSTEM_AUTOSTART_POINTS_TO_USER_HOME",
    "SYSTEM_KEY_POINTS_TO_USER_HOME",
    "SYSTEM_LD_PRELOAD_POINTS_TO_USER_HOME",
    "CROSS_BOUNDARY_USER_HOME_EXECUTION",
    "CROSS_BOUNDARY_EXECUTION",
    "CROSS_BOUNDARY_TEMP_EXECUTION",
    "LD_SO_PRELOAD_ENTRY",
    "REVERSE_SHELL_PATTERN",
    "REVERSE_SHELL",
    "PAM_PERMIT_AUTH_BYPASS",
    "SUDOERS_ENV_KEEP_LD_PRELOAD",
    "ENVIRONMENT_LD_PRELOAD",
    "FORCED_COMMAND_TMP",
    "KEYS_FILE_IN_TMP",
    "COMMAND_IN_TMP",
    "COMMAND_IN_USER_HOME",
}

HIGH_FLAGS: set[str] = {
    "BASE64_PAYLOAD",
    "OBFUSCATED_COMMAND",
    "DOWNLOAD_CRADLE",
    "PROMPT_COMMAND_HOOK",
    "SUDOERS_NOPASSWD",
    "SUDOERS_NO_AUTHENTICATE",
    "SSH_FORCED_COMMAND",
    "SSHD_AUTHORIZED_KEYS_COMMAND",
    "SSHD_PERMIT_EMPTY_PASSWORDS",
    "SSH_ENVIRONMENT_INJECTION",
    "PAM_EXEC_HOOK",
    "HIDDEN_PATH_EXECUTION",
    "EXEC_FROM_TMP_OR_DEV_SHM",
    "SUSPICIOUS_PATH_TMP",
    "CRON_EXECUTES_FROM_TMP",
    "SUSPICIOUS_SHELL_EXECUTION",
    "SUSPICIOUS_ALIAS_OR_FUNCTION",
    "LD_CONF_UNTRUSTED_PATH",
    "KEYS_FILE_IN_USER_HOME",
}

MEDIUM_FLAGS: set[str] = {
    "ROOT_AUTHORIZED_KEY",
    "SSHD_PERMIT_ROOT_LOGIN",
    "SSHD_CUSTOM_AUTHORIZED_KEYS_FILE",
    "USER_LINGER_ENABLED",
    "USER_XDG_AUTOSTART",
    "RC_LOCAL_ACTIVE_COMMANDS",
    "SUSPICIOUS_INIT_SCRIPT",
    "REBOOT_PERSISTENCE",
    "UNCOMMON_SSH_KEY_COMMENT",
    "CRON_SCHEDULE_HIGH_FREQUENCY",
    "NON_ROOT_USER_PATH",
}

LEVEL_SCORE: dict[RiskLevel, int] = {
    RiskLevel.CRITICAL: 4,
    RiskLevel.HIGH: 3,
    RiskLevel.MEDIUM: 2,
    RiskLevel.INFO: 1,
}


def _extract_finding_flags(finding: Finding) -> set[str]:
    """Extract all flag strings from finding details.

    Args:
        finding: The finding object to inspect.

    Returns:
        Set of uppercase string flag identifiers.
    """
    raw = finding.details.get("flags", [])
    if isinstance(raw, str):
        return {raw}
    if isinstance(raw, (list, tuple, set)):
        return {str(item) for item in raw}
    return set()


def evaluate_risk_level(finding: Finding) -> RiskLevel:
    """Evaluate flags and category to determine appropriate RiskLevel.

    Args:
        finding: The finding object to evaluate.

    Returns:
        Assigned RiskLevel enum value.
    """
    flags = _extract_finding_flags(finding)
    cat = (finding.category or "").lower()
    path = (finding.path or "").lower()

    if path.startswith(("/var/spool/cron/", "/var/cron/")):
        is_system_path = posixpath.basename(path) == "root"
    else:
        is_system_path = path.startswith(("/etc/", "/lib/", "/usr/lib/")) or (
            "system" in cat and not cat.startswith("user_")
        )
    is_system_exec = is_system_path and any(
        tok in cat or tok in path for tok in ("systemd", "cron", "pam", "sudoers")
    )

    # 1. Check CRITICAL conditions
    if cat.startswith("cross_boundary"):
        return RiskLevel.CRITICAL

    if any(f in flags for f in CRITICAL_FLAGS):
        return RiskLevel.CRITICAL

    if cat == "ld_preload_hijack" or "ld.so.preload" in path:
        return RiskLevel.CRITICAL

    # Execution from /dev/shm or /tmp in system services, cron, PAM, or sudoers
    if is_system_exec:
        temp_flags = {
            "SUSPICIOUS_PATH_TMP",
            "CRON_EXECUTES_FROM_TMP",
            "EXEC_FROM_TMP_OR_DEV_SHM",
            "CROSS_BOUNDARY_TEMP_EXECUTION",
        }
        if flags.intersection(temp_flags):
            return RiskLevel.CRITICAL

        target_bin = str(finding.details.get("target_binary_path", ""))
        exec_start = str(finding.details.get("exec_start", ""))
        if extract_executed_temp_path(target_bin) or extract_executed_temp_path(
            exec_start
        ):
            return RiskLevel.CRITICAL

    # 2. Check HIGH / MEDIUM / INFO without downgrading an explicitly higher level
    if flags & HIGH_FLAGS or (
        "sudoers" in cat and "nopasswd" in str(finding.raw_content or "").lower()
    ):
        computed = RiskLevel.HIGH
    elif flags & MEDIUM_FLAGS:
        computed = RiskLevel.MEDIUM
    else:
        computed = RiskLevel.INFO

    if LEVEL_SCORE.get(finding.risk_level, 0) > LEVEL_SCORE[computed]:
        return finding.risk_level
    return computed


def with_evaluated_risk(finding: Finding) -> Finding:
    """Assign finding.risk_level via evaluate_risk_level and return the finding."""
    finding.risk_level = evaluate_risk_level(finding)
    return finding


def _details_signature(details: dict[str, Any]) -> str:
    """Return a stable string signature for a finding's details dictionary.

    Args:
        details: Finding details dictionary to fingerprint.

    Returns:
        String signature used as the deduplication key component.
    """
    try:
        return json.dumps(details, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(details)


def score_and_rank_findings(findings: list[Finding]) -> list[Finding]:
    """Score, deduplicate, rank, and assign sequential IDs to findings.

    Args:
        findings: Unranked list of findings from parsers or analyzers.

    Returns:
        Ranked, deduplicated list of findings sorted by severity and path,
        with sequential identifiers (FINDING-001, FINDING-002, ...).
    """
    if not findings:
        return []

    # 1. Evaluate risk level for each finding
    for finding in findings:
        finding.risk_level = evaluate_risk_level(finding)

    # 2. Deduplicate findings with identical (path, category, details, raw_content)
    dedup_map: dict[tuple[str, str, str, str], Finding] = {}
    for finding in findings:
        key = (
            finding.path or "",
            finding.category or "",
            _details_signature(finding.details),
            finding.raw_content or "",
        )
        if key not in dedup_map:
            dedup_map[key] = finding
        else:
            existing = dedup_map[key]
            # Retain finding with higher severity if duplicates differ
            if LEVEL_SCORE.get(finding.risk_level, 0) > LEVEL_SCORE.get(
                existing.risk_level, 0
            ):
                dedup_map[key] = finding

    unique_findings = list(dedup_map.values())

    # 3. Sort findings by severity (CRITICAL -> HIGH -> MEDIUM -> INFO) and path
    unique_findings.sort(
        key=lambda f: (
            -LEVEL_SCORE.get(f.risk_level, 0),
            f.path or "",
        )
    )

    # 4. Assign sequential finding IDs
    for idx, finding in enumerate(unique_findings, start=1):
        finding.id = f"FINDING-{idx:03d}"

    return unique_findings


__all__ = [
    "LEVEL_SCORE",
    "evaluate_risk_level",
    "score_and_rank_findings",
    "with_evaluated_risk",
]
