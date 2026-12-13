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
"""Linux cron and anacron persistence parser submodule (MITRE ATT&CK T1053.003)."""

from __future__ import annotations

import posixpath
import re
from typing import Any

from src.utils.linux_heuristics import (
    extract_executed_temp_path,
    extract_executed_user_home_path,
    extract_inline_base64,
    has_download_cradle,
    has_obfuscated_command,
    has_reverse_shell,
)
from src.utils.models import AnalysisTarget, Finding
from src.utils.scoring_engine import with_evaluated_risk

# MITRE ATT&CK Technique ID
TECHNIQUE_ID: str = "T1053.003"

# Common regex patterns for threat detection in cron jobs
ENV_VAR_REGEX: re.Pattern[str] = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")
POSIX_USER_REGEX: re.Pattern[str] = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.-]*\$?$")
HIDDEN_PATH_REGEX: re.Pattern[str] = re.compile(r"/\.[a-zA-Z0-9_][a-zA-Z0-9_.-]*")

CRON_COMMAND_NAMES: frozenset[str] = frozenset(
    {
        "ash",
        "awk",
        "base64",
        "bash",
        "busybox",
        "cat",
        "chmod",
        "cp",
        "csh",
        "curl",
        "dash",
        "echo",
        "env",
        "eval",
        "exec",
        "fetch",
        "find",
        "flock",
        "gawk",
        "ionice",
        "ksh",
        "lua",
        "mkfifo",
        "mknod",
        "mv",
        "nc",
        "nc.openbsd",
        "nc.traditional",
        "ncat",
        "netcat",
        "nice",
        "nohup",
        "openssl",
        "perl",
        "php",
        "printf",
        "python",
        "python2",
        "python3",
        "rm",
        "ruby",
        "setsid",
        "sh",
        "socat",
        "su",
        "sudo",
        "tar",
        "tcsh",
        "telnet",
        "timeout",
        "wget",
        "zsh",
    }
)


def _is_crontab_user_token(candidate: str, remainder: str) -> bool:
    """Return True when candidate looks like a system-crontab username rather than a command."""
    if not POSIX_USER_REGEX.match(candidate):
        return False
    if candidate.lower() in CRON_COMMAND_NAMES:
        return False
    rem = remainder.lstrip()
    return bool(rem) and not rem.startswith(("-", "|", ">", "<", ";", "&"))


def extract_and_decode_base64(text: str) -> tuple[str | None, str | None]:
    """Extract and decode inline base64 payloads when a decoder command is present."""
    return extract_inline_base64(text)


class LinuxCronParser:
    """Parser and threat analyzer for Linux crontabs and scheduled tasks."""

    def parse(self, target: AnalysisTarget) -> list[Finding]:
        """Analyze cron and anacron persistence artifacts on the given target.

        Args:
            target: The analysis target (mounted filesystem or loose artifacts).

        Returns:
            List of findings representing scheduled tasks and persistence anomalies.
        """
        findings: list[Finding] = []
        processed_paths: set[str] = set()

        # 1. System crontabs (/etc/crontab, /etc/cron.d/*)
        if target.exists("/etc/crontab"):
            findings.extend(self._parse_system_crontab(target, "/etc/crontab"))
            processed_paths.add("/etc/crontab")

        for path in target.glob("/etc/cron.d/*"):
            if path not in processed_paths:
                findings.extend(self._parse_system_crontab(target, path))
                processed_paths.add(path)

        # 2. Anacrontab (/etc/anacrontab)
        if target.exists("/etc/anacrontab"):
            findings.extend(self._parse_anacrontab(target, "/etc/anacrontab"))
            processed_paths.add("/etc/anacrontab")

        # 3. User crontabs (/var/spool/cron/crontabs/*, /var/spool/cron/*, /var/cron/tabs/*, /var/cron/*)
        for pattern in ("/var/spool/cron/crontabs/*", "/var/cron/tabs/*"):
            for path in target.glob(pattern):
                if path not in processed_paths:
                    findings.extend(self._parse_user_crontab(target, path))
                    processed_paths.add(path)

        for pattern, subdir in (
            ("/var/spool/cron/*", "crontabs"),
            ("/var/cron/*", "tabs"),
        ):
            for path in target.glob(pattern):
                if posixpath.basename(path) == subdir:
                    continue
                if path not in processed_paths:
                    findings.extend(self._parse_user_crontab(target, path))
                    processed_paths.add(path)

        # 4. Periodic script directories (/etc/cron.hourly/*, etc.)
        for period in ("hourly", "daily", "weekly", "monthly"):
            pattern = f"/etc/cron.{period}/*"
            for path in target.glob(pattern):
                if path not in processed_paths:
                    findings.extend(self._parse_cron_script(target, path, period))
                    processed_paths.add(path)

        return findings

    def _parse_system_crontab(
        self,
        target: AnalysisTarget,
        virtual_path: str,
    ) -> list[Finding]:
        """Parse system crontabs (/etc/crontab and /etc/cron.d/*).

        Args:
            target: Analysis target providing filesystem access.
            virtual_path: Virtual path of the system crontab file.

        Returns:
            List of findings generated from crontab lines.
        """
        content = target.read_text(virtual_path)
        if content is None:
            return []

        findings: list[Finding] = []
        lines = content.splitlines()

        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if ENV_VAR_REGEX.match(stripped):
                continue

            schedule = ""
            user = "root"
            command = ""

            # Check special schedules: @reboot, @daily, etc.
            if stripped.startswith("@"):
                parts = stripped.split(None, 2)
                if len(parts) < 2:
                    continue
                schedule = parts[0]
                if len(parts) >= 3 and _is_crontab_user_token(parts[1], parts[2]):
                    user = parts[1]
                    command = parts[2]
                else:
                    user = "root"
                    command = " ".join(parts[1:])
            else:
                parts = stripped.split(None, 6)
                if len(parts) < 6:
                    continue
                schedule = " ".join(parts[:5])
                if len(parts) >= 7 and _is_crontab_user_token(parts[5], parts[6]):
                    user = parts[5]
                    command = parts[6]
                else:
                    user = "root"
                    command = " ".join(parts[5:])

            finding = self._build_finding(
                virtual_path=virtual_path,
                schedule=schedule,
                user=user,
                command=command,
                raw_content=line,
                is_system_context=True,
                default_category="cron_job",
            )
            findings.append(finding)

        return findings

    def _parse_anacrontab(
        self,
        target: AnalysisTarget,
        virtual_path: str,
    ) -> list[Finding]:
        """Parse /etc/anacrontab period/delay/job-id/command entries.

        Args:
            target: Analysis target providing filesystem access.
            virtual_path: Virtual path of the anacrontab file.

        Returns:
            List of findings from anacrontab entries.
        """
        content = target.read_text(virtual_path)
        if content is None:
            return []

        findings: list[Finding] = []
        lines = content.splitlines()

        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if ENV_VAR_REGEX.match(stripped):
                continue

            parts = stripped.split(None, 3)
            if len(parts) < 4:
                continue

            period, delay, job_id, command = parts
            schedule = f"period={period}, delay={delay}"
            user = "root"

            extra_details: dict[str, Any] = {
                "period": period,
                "delay": delay,
                "job_id": job_id,
            }

            finding = self._build_finding(
                virtual_path=virtual_path,
                schedule=schedule,
                user=user,
                command=command,
                raw_content=line,
                is_system_context=True,
                default_category="anacron_job",
                extra_details=extra_details,
            )
            findings.append(finding)

        return findings

    def _parse_user_crontab(
        self,
        target: AnalysisTarget,
        virtual_path: str,
    ) -> list[Finding]:
        """Parse user crontabs (/var/spool/cron/crontabs/* and /var/spool/cron/*).

        Args:
            target: Analysis target providing filesystem access.
            virtual_path: Virtual path of the user crontab file.

        Returns:
            List of findings parsed from the user crontab.
        """
        content = target.read_text(virtual_path)
        if content is None:
            return []

        # Derive user from the filename
        default_user = posixpath.basename(virtual_path)
        is_root_crontab = default_user == "root"

        findings: list[Finding] = []
        lines = content.splitlines()

        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if ENV_VAR_REGEX.match(stripped):
                continue

            schedule = ""
            user = default_user
            command = ""

            if stripped.startswith("@"):
                parts = stripped.split(None, 1)
                schedule = parts[0]
                command = parts[1] if len(parts) > 1 else ""
            else:
                parts = stripped.split(None, 5)
                if len(parts) >= 6:
                    schedule = " ".join(parts[:5])
                    command = parts[5]
                elif len(parts) >= 5:
                    schedule = " ".join(parts[:5])
                    command = ""
                else:
                    continue

            finding = self._build_finding(
                virtual_path=virtual_path,
                schedule=schedule,
                user=user,
                command=command,
                raw_content=line,
                is_system_context=is_root_crontab,
                default_category="cron_job",
            )
            findings.append(finding)

        return findings

    def _parse_cron_script(
        self,
        target: AnalysisTarget,
        virtual_path: str,
        period: str,
    ) -> list[Finding]:
        """Parse scripts in /etc/cron.hourly/, /etc/cron.daily/, etc.

        Args:
            target: Analysis target providing filesystem access.
            virtual_path: Virtual path of the cron script file.
            period: Cron execution periodicity string (e.g. 'daily', 'hourly').

        Returns:
            List containing generated finding if script is present and non-empty.
        """
        symlink_target = target.resolve_symlink(virtual_path)
        if symlink_target == "/dev/null":
            return []

        content = target.read_text(virtual_path)
        if content is None:
            if not symlink_target:
                return []
            raw_content = f"symlink -> {symlink_target}"
            active_body = ""
        else:
            if not content.strip() and not symlink_target:
                return []
            active_body = "\n".join(
                line.strip()
                for line in content.splitlines()
                if line.strip() and not line.strip().startswith("#")
            )
            if not active_body and not symlink_target:
                return []
            raw_content = content

        user = "root"
        schedule = period
        command = virtual_path

        extra_details: dict[str, Any] = {
            "script_path": virtual_path,
        }
        if symlink_target:
            extra_details["symlink_target"] = symlink_target

        finding = self._build_finding(
            virtual_path=virtual_path,
            schedule=schedule,
            user=user,
            command=command,
            raw_content=raw_content,
            is_system_context=True,
            default_category="cron_script",
            extra_details=extra_details,
            script_body=active_body,
        )
        return [finding]

    def _build_finding(
        self,
        virtual_path: str,
        schedule: str,
        user: str,
        command: str,
        raw_content: str,
        is_system_context: bool,
        default_category: str,
        extra_details: dict[str, Any] | None = None,
        script_body: str | None = None,
    ) -> Finding:
        """Evaluate heuristic flags, risk levels, and construct a Finding object.

        Args:
            virtual_path: Virtual path of the cron artifact.
            schedule: Cron schedule string.
            user: Associated username.
            command: Command string executed by the cron job.
            raw_content: Raw configuration line or script text.
            is_system_context: Whether executed in system/root context.
            default_category: Fallback finding category name.
            extra_details: Optional dictionary of additional metadata.
            script_body: Optional entire script content if analyzing a script file.

        Returns:
            Constructed Finding object with heuristic flags and risk level.
        """
        flags: list[str] = []
        details: dict[str, Any] = {
            "schedule": schedule,
            "user": user,
            "command": command,
            "flags": flags,
        }
        if extra_details:
            details.update(extra_details)

        analysis_text = f"{command} {virtual_path}"
        if script_body:
            analysis_text += f"\n{script_body}"
        if extra_details and "symlink_target" in extra_details:
            analysis_text += f" {extra_details['symlink_target']}"

        # 1. Base64 payload & obfuscation check
        _, decoded_payload = extract_and_decode_base64(analysis_text)
        if decoded_payload is not None:
            flags.append("BASE64_PAYLOAD")
            flags.append("OBFUSCATED_COMMAND")

        if "OBFUSCATED_COMMAND" not in flags and has_obfuscated_command(analysis_text):
            flags.append("OBFUSCATED_COMMAND")

        combined_text = analysis_text
        if decoded_payload:
            combined_text += f"\n{decoded_payload}"

        # 2. Reverse shell detection
        if has_reverse_shell(combined_text) or re.search(
            r"\b(?:nc|ncat|netcat)(?:\.traditional|\.openbsd)?\s+\d{1,3}(?:\.\d{1,3}){3}\s+\d+",
            combined_text,
        ):
            flags.append("REVERSE_SHELL_PATTERN")

        # 3. Download cradle detection
        if has_download_cradle(combined_text):
            flags.append("DOWNLOAD_CRADLE")

        # 4. Execution from /tmp, /var/tmp, or /dev/shm
        symlink_tgt = (
            str(extra_details.get("symlink_target", "")) if extra_details else ""
        )
        if any(
            extract_executed_temp_path(part)
            for part in (command, script_body or "", symlink_tgt, decoded_payload or "")
            if part
        ):
            flags.append("EXEC_FROM_TMP_OR_DEV_SHM")

        # 5. Hidden path execution (/.hidden_file or /.hidden_dir)
        if HIDDEN_PATH_REGEX.search(combined_text) or posixpath.basename(
            virtual_path
        ).startswith("."):
            flags.append("HIDDEN_PATH_EXECUTION")

        # 6. Reboot persistence
        if "@reboot" in schedule:
            flags.append("REBOOT_PERSISTENCE")

        # 7. Cross-boundary execution (/home/* execution under system context)
        home_res: tuple[str, str] | None = None
        if is_system_context:
            for part in (
                command,
                script_body or "",
                symlink_tgt,
                decoded_payload or "",
            ):
                if part:
                    home_res = extract_executed_user_home_path(part)
                    if home_res:
                        break
        if home_res:
            flags.append("SYSTEM_CRON_POINTS_TO_USER_HOME")
            flags.append("NON_ROOT_USER_PATH")
            details["target_binary_path"] = home_res[0]
            details["target_binary_owner"] = home_res[1]

        # 8. High frequency schedule
        if schedule.strip() == "* * * * *":
            flags.append("CRON_SCHEDULE_HIGH_FREQUENCY")

        # Category determination
        if "SYSTEM_CRON_POINTS_TO_USER_HOME" in flags:
            category = "cross_boundary_cron"
        else:
            category = default_category

        return with_evaluated_risk(
            Finding(
                id="",
                category=category,
                technique_id=TECHNIQUE_ID,
                path=virtual_path,
                details=details,
                raw_content=raw_content,
                decoded_payload=decoded_payload,
            )
        )


def analyze_cron(target: AnalysisTarget) -> list[Finding]:
    """Analyze Linux cron and anacron persistence mechanisms on an AnalysisTarget.

    Args:
        target: The target filesystem or staging collection.

    Returns:
        List of persistence findings.
    """
    return LinuxCronParser().parse(target)


__all__ = [
    "LinuxCronParser",
    "analyze_cron",
    "extract_and_decode_base64",
]
