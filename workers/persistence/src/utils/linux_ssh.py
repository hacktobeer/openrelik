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
"""Linux SSH Authorized Keys and sshd_config persistence extractor."""

from __future__ import annotations

import base64
import binascii
import fnmatch
import hashlib
import posixpath
import re
from typing import Any

from src.utils.linux_heuristics import (
    BASE64_CMD_PATTERN,
    decode_inline_base64,
    extract_executed_user_home_path,
    has_reverse_shell,
)
from src.utils.models import (
    AnalysisTarget,
    Finding,
    normalize_virtual_path,
)
from src.utils.scoring_engine import with_evaluated_risk

TECHNIQUE_ID: str = "T1098.004"
CATEGORY_AUTHORIZED_KEYS: str = "ssh_authorized_keys"
CATEGORY_SSHD_CONFIG: str = "sshd_config_override"

SUSPICIOUS_TMP_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"/tmp/"),
    re.compile(r"/var/tmp/"),
    re.compile(r"/dev/shm/"),
    re.compile(r"/run/shm/"),
]

UNCOMMON_COMMENT_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"^$"),
    re.compile(r"^root@localhost$", re.IGNORECASE),
    re.compile(r".*@localhost$", re.IGNORECASE),
    re.compile(r"^test(@.*)?$", re.IGNORECASE),
    re.compile(r"^temp(@.*)?$", re.IGNORECASE),
    re.compile(r"^deploy-bot.*", re.IGNORECASE),
    re.compile(r"^ci-bot.*", re.IGNORECASE),
    re.compile(r"^backup.*", re.IGNORECASE),
    re.compile(r"^backdoor.*", re.IGNORECASE),
]

STANDARD_AUTHORIZED_KEYS_PATTERNS: set[str] = {
    ".ssh/authorized_keys",
    ".ssh/authorized_keys2",
    "%h/.ssh/authorized_keys",
    "%h/.ssh/authorized_keys2",
    "~/.ssh/authorized_keys",
    "~/.ssh/authorized_keys2",
}


def _is_ssh_key_type(token: str) -> bool:
    """Check if token matches known SSH public key algorithm types.

    Args:
        token: Key algorithm token string.

    Returns:
        True if token matches standard OpenSSH key algorithm prefixes, False otherwise.
    """
    return token.startswith(("ssh-", "ecdsa-", "sk-"))


def parse_options_list(tokens: list[str]) -> dict[str, Any]:
    """Parse comma- or space-delimited authorized_keys options respecting quoted strings.

    Args:
        tokens: Option string tokens preceding the public key algorithm.

    Returns:
        Dictionary mapping option names to string values or True for boolean flags.
    """
    options: dict[str, Any] = {}
    combined = ",".join(tokens)
    parts: list[str] = []
    current: list[str] = []
    in_quotes = False
    escape = False

    for ch in combined:
        if escape:
            current.append(ch)
            escape = False
            continue
        if ch == "\\":
            escape = True
            current.append(ch)
            continue
        if ch == '"':
            in_quotes = not in_quotes
            current.append(ch)
            continue
        if ch == "," and not in_quotes:
            part = "".join(current).strip()
            if part:
                parts.append(part)
            current = []
        else:
            current.append(ch)

    if current:
        part = "".join(current).strip()
        if part:
            parts.append(part)

    for item in parts:
        if "=" in item:
            k, v = item.split("=", 1)
            k = k.strip()
            v = v.strip()
            if v.startswith('"') and v.endswith('"') and len(v) >= 2:
                v = v[1:-1]
            if k in options:
                existing = options[k]
                if isinstance(existing, list):
                    existing.append(v)
                else:
                    options[k] = [existing, v]
            else:
                options[k] = v
        else:
            options[item.strip()] = True

    return options


def parse_authorized_keys_line(raw_line: str) -> dict[str, Any] | None:
    """Parse a single line from an authorized_keys file.

    Args:
        raw_line: Raw line text from authorized_keys file.

    Returns:
        Dictionary with 'options', 'key_type', 'key_blob', and 'comment',
        or None if line is blank, comment, or malformed.
    """
    line = raw_line.strip()
    if not line or line.startswith("#"):
        return None

    idx = 0
    in_quotes = False
    escape = False
    tokens: list[str] = []
    current: list[str] = []

    while idx < len(line):
        ch = line[idx]
        if escape:
            current.append(ch)
            escape = False
            idx += 1
            continue
        if ch == "\\":
            escape = True
            current.append(ch)
            idx += 1
            continue
        if ch == '"':
            in_quotes = not in_quotes
            current.append(ch)
            idx += 1
            continue
        if not in_quotes and ch in (" ", "\t"):
            if current:
                token_str = "".join(current)
                tokens.append(token_str)
                current = []
                if _is_ssh_key_type(token_str):
                    break
            idx += 1
        else:
            current.append(ch)
            idx += 1

    if current:
        tokens.append("".join(current))

    if not tokens or not _is_ssh_key_type(tokens[-1]):
        return None

    key_type = tokens[-1]
    options_tokens = tokens[:-1]

    rest = line[idx:].lstrip()
    if not rest:
        return None

    rest_parts = rest.split(None, 1)
    key_blob = rest_parts[0]
    comment = rest_parts[1] if len(rest_parts) > 1 else ""

    options = parse_options_list(options_tokens)

    return {
        "options": options,
        "key_type": key_type,
        "key_blob": key_blob,
        "comment": comment,
    }


def get_fingerprint_and_prefix(key_blob: str) -> tuple[str, str]:
    """Derive OpenSSH SHA256 fingerprint and prefix snippet from a base64 key blob.

    Args:
        key_blob: Base64-encoded public key payload.

    Returns:
        Tuple of (sha256_fingerprint, prefix_snippet).
    """
    prefix = key_blob[:32] + "..." if len(key_blob) > 32 else key_blob
    try:
        padded = key_blob
        missing_padding = len(padded) % 4
        if missing_padding:
            padded += "=" * (4 - missing_padding)
        raw_key = base64.b64decode(padded)
        sha256_hash = hashlib.sha256(raw_key).digest()
        b64_hash = base64.b64encode(sha256_hash).decode("ascii").rstrip("=")
        fingerprint = f"SHA256:{b64_hash}"
    except (ValueError, binascii.Error, TypeError):
        fingerprint = prefix
    return fingerprint, prefix


def infer_user_from_path(vpath: str) -> str:
    """Infer target operating system user from authorized_keys virtual path.

    Args:
        vpath: Virtual path of the key file.

    Returns:
        Inferred username string (e.g. 'root', or user from /home/<user>/).
    """
    norm = normalize_virtual_path(vpath)
    if norm.startswith("/root/") or norm == "/root":
        return "root"
    m = re.match(r"^/home/([^/]+)/", norm)
    if m:
        return m.group(1)
    base = posixpath.basename(norm)
    if base not in ("authorized_keys", "authorized_keys2"):
        return base
    return "unknown"


def _extract_percent_u_user(base_pat: str, vpath: str) -> str | None:
    """Extract the username matched by %u in an AuthorizedKeysFile pattern."""
    norm_pat = normalize_virtual_path(base_pat)
    rx_parts: list[str] = ["^"]
    first_u = True
    i = 0
    while i < len(norm_pat):
        if norm_pat[i : i + 2] == "%u":
            rx_parts.append("(?P<user>[^/]+)" if first_u else "[^/]+")
            first_u = False
            i += 2
        elif norm_pat[i] == "*":
            rx_parts.append("[^/]*")
            i += 1
        else:
            rx_parts.append(re.escape(norm_pat[i]))
            i += 1
    rx_parts.append("$")
    m = re.match("".join(rx_parts), normalize_virtual_path(vpath))
    return m.group("user") if m and "user" in m.groupdict() else None


def parse_sshd_line(line: str) -> tuple[str, str] | None:
    """Parse a single sshd_config line into (keyword, value) tuple.

    Args:
        line: Configuration line from sshd_config.

    Returns:
        Tuple of (directive_keyword, directive_value) or None if invalid or comment.
    """
    clean = line.strip()
    if not clean or clean.startswith("#"):
        return None

    kw: str | None = None
    val: str | None = None
    if "=" in clean:
        parts = clean.split("=", 1)
        cand_kw = parts[0].strip()
        if " " not in cand_kw:
            kw, val = cand_kw, parts[1].strip()

    if kw is None:
        parts = clean.split(None, 1)
        if len(parts) == 2:
            kw, val = parts[0].strip(), parts[1].strip()

    if kw is None or val is None:
        return None

    if not val.startswith('"') and " #" in val:
        val = val.split(" #", 1)[0].strip()
    if val.startswith('"') and val.endswith('"') and len(val) >= 2:
        val = val[1:-1]
    return kw, val


class LinuxSSHParser:
    """Parser and threat detector for SSH authorized keys and sshd daemon configurations."""

    def __init__(self, target: AnalysisTarget) -> None:
        """Initialize with an AnalysisTarget.

        Args:
            target: The AnalysisTarget providing file access.
        """
        self.target: AnalysisTarget = target
        self.findings: list[Finding] = []
        self.custom_keys_file_patterns: list[str] = []

    def parse(self) -> list[Finding]:
        """Execute full SSH inspection across daemon configs and authorized key stores.

        Returns:
            List of detected SSH persistence findings.
        """
        self.findings = []
        self.custom_keys_file_patterns = []

        # 1. Parse sshd_config files first (extracts overrides and custom AuthorizedKeysFile directives)
        self._parse_sshd_configs()

        # 2. Parse authorized_keys files (root, user homes, and custom paths)
        self._parse_authorized_keys_files()

        return self.findings

    def _parse_sshd_configs(self) -> None:
        """Scan /etc/ssh/sshd_config and /etc/ssh/sshd_config.d/* for security risks."""
        config_paths: set[str] = set()

        if self.target.exists("/etc/ssh/sshd_config"):
            config_paths.add("/etc/ssh/sshd_config")

        for p in self.target.glob("/etc/ssh/sshd_config.d/*"):
            config_paths.add(p)

        # Broad catch for loose/staged sshd_config files only. Avoid a full
        # filesystem walk on mounted images; standard locations are covered above.
        for vpath in self.target.virtual_paths:
            if fnmatch.fnmatch(vpath, "*sshd_config*"):
                config_paths.add(vpath)

        for config_path in sorted(config_paths):
            content = self.target.read_text(config_path)
            if content is None:
                continue

            for line_no, raw_line in enumerate(content.splitlines(), start=1):
                parsed = parse_sshd_line(raw_line)
                if not parsed:
                    continue

                keyword, value = parsed
                kw_lower = keyword.lower()

                if kw_lower == "permitrootlogin":
                    self._check_permit_root_login(config_path, raw_line, line_no, value)
                elif kw_lower == "permitemptypasswords":
                    self._check_permit_empty_passwords(
                        config_path, raw_line, line_no, value
                    )
                elif kw_lower == "authorizedkeyscommand":
                    self._check_authorized_keys_command(
                        config_path, raw_line, line_no, value
                    )
                elif kw_lower == "authorizedkeysfile":
                    self._check_authorized_keys_file(
                        config_path, raw_line, line_no, value
                    )

    def _check_permit_root_login(
        self, config_path: str, raw_line: str, line_no: int, value: str
    ) -> None:
        """Check PermitRootLogin directive for permissive settings.

        Args:
            config_path: Virtual configuration file path.
            raw_line: Raw configuration line.
            line_no: 1-based line number.
            value: Configured directive value.
        """
        if value.strip().lower() == "yes":
            self.findings.append(
                with_evaluated_risk(
                    Finding(
                        category=CATEGORY_SSHD_CONFIG,
                        technique_id=TECHNIQUE_ID,
                        path=config_path,
                        details={
                            "directive": "PermitRootLogin",
                            "value": value,
                            "line_number": line_no,
                            "flags": ["SSHD_PERMIT_ROOT_LOGIN"],
                        },
                        raw_content=raw_line.strip(),
                    )
                )
            )

    def _check_permit_empty_passwords(
        self, config_path: str, raw_line: str, line_no: int, value: str
    ) -> None:
        """Check PermitEmptyPasswords directive.

        Args:
            config_path: Virtual configuration file path.
            raw_line: Raw configuration line.
            line_no: 1-based line number.
            value: Configured directive value.
        """
        if value.strip().lower() == "yes":
            self.findings.append(
                with_evaluated_risk(
                    Finding(
                        category=CATEGORY_SSHD_CONFIG,
                        technique_id=TECHNIQUE_ID,
                        path=config_path,
                        details={
                            "directive": "PermitEmptyPasswords",
                            "value": value,
                            "line_number": line_no,
                            "flags": ["SSHD_PERMIT_EMPTY_PASSWORDS"],
                        },
                        raw_content=raw_line.strip(),
                    )
                )
            )

    def _check_authorized_keys_command(
        self, config_path: str, raw_line: str, line_no: int, value: str
    ) -> None:
        """Check AuthorizedKeysCommand directive for suspicious scripts.

        Args:
            config_path: Virtual configuration file path.
            raw_line: Raw configuration line.
            line_no: 1-based line number.
            value: Configured command line string.
        """
        cmd_val = value.strip()
        if not cmd_val or cmd_val.lower() == "none":
            return

        flags = ["SSHD_AUTHORIZED_KEYS_COMMAND"]
        if any(pat.search(cmd_val) for pat in SUSPICIOUS_TMP_PATTERNS):
            flags.append("COMMAND_IN_TMP")
        elif "/home/" in cmd_val:
            flags.append("COMMAND_IN_USER_HOME")

        self.findings.append(
            with_evaluated_risk(
                Finding(
                    category=CATEGORY_SSHD_CONFIG,
                    technique_id=TECHNIQUE_ID,
                    path=config_path,
                    details={
                        "directive": "AuthorizedKeysCommand",
                        "value": cmd_val,
                        "line_number": line_no,
                        "flags": flags,
                    },
                    raw_content=raw_line.strip(),
                )
            )
        )

    def _check_authorized_keys_file(
        self, config_path: str, raw_line: str, line_no: int, value: str
    ) -> None:
        """Check AuthorizedKeysFile directive for non-standard paths.

        Args:
            config_path: Virtual configuration file path.
            raw_line: Raw configuration line.
            line_no: 1-based line number.
            value: Configured path specification.
        """
        path_tokens = value.split()
        non_standard: list[str] = []

        for token in path_tokens:
            clean_token = token.strip()
            # Standard paths are located in .ssh/ directory
            if clean_token in STANDARD_AUTHORIZED_KEYS_PATTERNS:
                continue
            if clean_token.startswith((".ssh/", "%h/.ssh/", "~/.ssh/")):
                continue
            non_standard.append(clean_token)
            self.custom_keys_file_patterns.append(clean_token)

        if not non_standard:
            return

        flags = ["SSHD_CUSTOM_AUTHORIZED_KEYS_FILE"]
        if any(
            any(pat.search(tok) for pat in SUSPICIOUS_TMP_PATTERNS)
            for tok in non_standard
        ):
            flags.append("KEYS_FILE_IN_TMP")
        elif any("/home/" in tok for tok in non_standard):
            flags.append("KEYS_FILE_IN_USER_HOME")

        self.findings.append(
            with_evaluated_risk(
                Finding(
                    category=CATEGORY_SSHD_CONFIG,
                    technique_id=TECHNIQUE_ID,
                    path=config_path,
                    details={
                        "directive": "AuthorizedKeysFile",
                        "value": value,
                        "custom_paths": non_standard,
                        "line_number": line_no,
                        "flags": flags,
                    },
                    raw_content=raw_line.strip(),
                )
            )
        )

    def _parse_authorized_keys_files(self) -> None:
        """Scan all identified authorized_keys files and evaluate key attributes."""
        files_to_scan: dict[str, str] = {}  # virtual_path -> user

        # 1. Root standard locations
        for p in ("/root/.ssh/authorized_keys", "/root/.ssh/authorized_keys2"):
            if self.target.exists(p):
                files_to_scan[p] = "root"

        # 2. User homes standard locations
        for p in self.target.glob("/home/*/.ssh/authorized_keys"):
            files_to_scan[p] = infer_user_from_path(p)
        for p in self.target.glob("/home/*/.ssh/authorized_keys2"):
            files_to_scan[p] = infer_user_from_path(p)

        # 3. Custom paths discovered in sshd_config
        for pattern in self.custom_keys_file_patterns:
            self._resolve_custom_pattern(pattern, files_to_scan)

        # 4. Loose or staged authorized_keys files
        for p in self.target.virtual_paths:
            norm = normalize_virtual_path(p)
            if not fnmatch.fnmatch(norm, "*authorized_keys*"):
                continue
            # Avoid scanning sshd_config or other non-key files
            if "sshd_config" in norm or norm.endswith(
                (".conf", ".c", ".h", ".py", ".md")
            ):
                continue
            if norm not in files_to_scan:
                files_to_scan[norm] = infer_user_from_path(norm)

        for vpath in sorted(files_to_scan.keys()):
            user = files_to_scan[vpath]
            self._scan_single_authorized_keys_file(vpath, user)

    def _resolve_custom_pattern(
        self, pattern: str, files_to_scan: dict[str, str]
    ) -> None:
        """Expand and add custom AuthorizedKeysFile directives to scan map.

        Args:
            pattern: Directive pattern containing %u, %h, or literal paths.
            files_to_scan: Target map to update with discovered paths and users.
        """
        norm_pat = pattern.strip()
        if norm_pat.startswith("~/"):
            norm_pat = "%h/" + norm_pat[2:]
        elif not norm_pat.startswith(("/", "%h")):
            norm_pat = "%h/" + norm_pat

        if "%u" in norm_pat:
            home_bases = ("/home/*", "/root") if "%h" in norm_pat else ("",)
            for base in home_bases:
                base_pat = norm_pat.replace("%h", base)
                glob_pat = base_pat.replace("%u", "*")
                for vpath in self.target.glob(glob_pat):
                    extracted = _extract_percent_u_user(base_pat, vpath)
                    user = (
                        "root"
                        if base == "/root" and vpath.startswith("/root/")
                        else (extracted or infer_user_from_path(vpath))
                    )
                    files_to_scan[vpath] = user
        elif "%h" in norm_pat:
            for base in ("/home/*", "/root"):
                glob_pat = norm_pat.replace("%h", base)
                for vpath in self.target.glob(glob_pat):
                    files_to_scan[vpath] = infer_user_from_path(vpath)
        else:
            if self.target.exists(norm_pat):
                files_to_scan[norm_pat] = infer_user_from_path(norm_pat)
            for vpath in self.target.glob(norm_pat):
                if vpath not in files_to_scan:
                    files_to_scan[vpath] = infer_user_from_path(vpath)

    def _scan_single_authorized_keys_file(self, vpath: str, user: str) -> None:
        """Scan and evaluate keys within an authorized_keys file.

        Args:
            vpath: Virtual file path.
            user: Operating system user associated with the key file.
        """
        content = self.target.read_text(vpath)
        if content is None:
            return

        is_root = user == "root" or vpath.startswith("/root/")

        for line_no, raw_line in enumerate(content.splitlines(), start=1):
            parsed = parse_authorized_keys_line(raw_line)
            if not parsed:
                continue

            options = parsed["options"]
            key_type = parsed["key_type"]
            key_blob = parsed["key_blob"]
            comment = parsed["comment"]

            flags: list[str] = ["SSH_AUTHORIZED_KEY_PRESENT"]
            if is_root:
                flags.append("ROOT_AUTHORIZED_KEY")

            decoded_payload: str | None = None

            # Check forced command option
            if "command" in options:
                flags.append("SSH_FORCED_COMMAND")
                cmd_str = str(options["command"])

                if any(pat.search(cmd_str) for pat in SUSPICIOUS_TMP_PATTERNS):
                    flags.append("FORCED_COMMAND_TMP")

                if has_reverse_shell(cmd_str):
                    flags.append("REVERSE_SHELL")

                if BASE64_CMD_PATTERN.search(cmd_str):
                    flags.append("BASE64_PAYLOAD")
                    decoded_payload = decode_inline_base64(cmd_str)
                    if decoded_payload:
                        if has_reverse_shell(decoded_payload):
                            flags.append("REVERSE_SHELL")
                        if any(
                            pat.search(decoded_payload)
                            for pat in SUSPICIOUS_TMP_PATTERNS
                        ):
                            flags.append("FORCED_COMMAND_TMP")

                if is_root and any(
                    extract_executed_user_home_path(part)
                    for part in (cmd_str, decoded_payload or "")
                    if part
                ):
                    flags.append("SYSTEM_KEY_POINTS_TO_USER_HOME")
                    flags.append("CROSS_BOUNDARY_EXECUTION")

            # Check environment injection option (may appear multiple times)
            if "environment" in options:
                flags.append("SSH_ENVIRONMENT_INJECTION")
                raw_env = options["environment"]
                env_vals = raw_env if isinstance(raw_env, list) else [raw_env]
                if any(
                    "LD_PRELOAD" in str(ev) or "LD_LIBRARY_PATH" in str(ev)
                    for ev in env_vals
                ):
                    flags.append("ENVIRONMENT_LD_PRELOAD")

            # Check uncommon comment
            if any(pat.match(comment) for pat in UNCOMMON_COMMENT_PATTERNS):
                flags.append("UNCOMMON_SSH_KEY_COMMENT")

            key_fingerprint, key_blob_prefix = get_fingerprint_and_prefix(key_blob)

            details: dict[str, Any] = {
                "user": user,
                "key_type": key_type,
                "comment": comment,
                "options": options,
                "flags": flags,
                "key_fingerprint": key_fingerprint,
                "key_blob_prefix": key_blob_prefix,
                "line_number": line_no,
            }
            if "command" in options:
                details["forced_command"] = options["command"]
            if "environment" in options:
                details["environment"] = options["environment"]

            self.findings.append(
                with_evaluated_risk(
                    Finding(
                        category=CATEGORY_AUTHORIZED_KEYS,
                        technique_id=TECHNIQUE_ID,
                        path=vpath,
                        details=details,
                        raw_content=raw_line.strip(),
                        decoded_payload=decoded_payload,
                    )
                )
            )


def analyze_ssh(target: AnalysisTarget) -> list[Finding]:
    """Analyze SSH authorized keys and daemon configuration files for persistence.

    Args:
        target: Target AnalysisTarget providing filesystem access.

    Returns:
        List of detected SSH persistence findings.
    """
    return LinuxSSHParser(target).parse()


__all__ = [
    "LinuxSSHParser",
    "analyze_ssh",
    "parse_authorized_keys_line",
    "parse_options_list",
    "parse_sshd_line",
]
