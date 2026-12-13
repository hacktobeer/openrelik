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
"""Shared threat-detection heuristics for Linux persistence parsers."""

from __future__ import annotations

import base64
import binascii
import posixpath
import re
import shlex

from src.utils.models import normalize_virtual_path

REVERSE_SHELL_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"/dev/tcp/", re.IGNORECASE),
    re.compile(r"/dev/udp/", re.IGNORECASE),
    re.compile(r"\b(?:ba|z)?sh\s+-i\b", re.IGNORECASE),
    re.compile(
        r"\b(?:nc|ncat|netcat)(?:\.traditional|\.openbsd)?\s+.*(?:-e|-c|--exec|--sh-exec)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bmkfifo\b", re.IGNORECASE),
    re.compile(r"\bpython[0-9.]*\s+-[a-zA-Z]*c\s+.*socket", re.IGNORECASE),
    re.compile(r"\bperl\s+.*socket", re.IGNORECASE),
    re.compile(r"\bsocat\b.*(?:exec|pty|system):", re.IGNORECASE),
    re.compile(r"\bphp\s+-r\s+.*(?:fsockopen|socket)", re.IGNORECASE),
    re.compile(r"\bruby\s+.*(?:rsocket|TCPSocket|socket)", re.IGNORECASE),
]

DOWNLOAD_CRADLE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(
        r"\b(?:curl|wget|fetch|lynx)\b[^|;\n\r]*\|\s*(?:sudo\s+)?(?:/bin/)?(?:ba|z|da|a)?sh\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:curl|wget)\b[^|;\n\r]*\|\s*(?:python[0-9.]*|perl)\b", re.IGNORECASE
    ),
    re.compile(
        r"\b(?:curl|wget)\b[^;\n\r]*(?:&&|;)\s*(?:chmod\s+\+x\b|(?:\./|/(?:tmp|var/tmp|dev/shm)/))",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:curl|wget)\b[^\n\r]*(?:--output|-o|-O|>)\s*(?:/tmp|/var/tmp|/dev/shm)/",
        re.IGNORECASE,
    ),
]

BASE64_CMD_PATTERN: re.Pattern[str] = re.compile(
    r"(?:base64\s+(?:-[a-zA-Z]*[dD][a-zA-Z]*|--decode)|openssl\s+enc\s+.*-d.*-base64|b64decode)",
    re.IGNORECASE,
)
OBFUSCATED_CMD_PATTERN: re.Pattern[str] = re.compile(
    r"(?:"
    r"\\[xX][2-9a-fA-F][0-9a-fA-F]|"
    r"\\(?:0[4-7]|[1-7][0-7])[0-7]|"
    r"\$\{IFS\}|\$IFS\b|"
    r"\$\{[0-9a-zA-Z_#]+:[0-9]+:[0-9]+\}|"
    r"\beval\s+['\"]?\$(?:[A-Za-z_{']|\(\s*(?:echo|printf|base64|curl|wget))"
    r")",
    re.IGNORECASE,
)

_ECHO_B64_RE: re.Pattern[str] = re.compile(
    r"(?:echo|printf)\s+(?:-[enE]+\s+)*['\"]?([A-Za-z0-9+/=]{8,})['\"]?\s*\|\s*(?:base64|openssl)",
    re.IGNORECASE,
)
_HERESTRING_B64_RE: re.Pattern[str] = re.compile(
    r"base64\s+(?:-[a-zA-Z]*[dD][a-zA-Z]*|--decode)\s*<<<\s*['\"]?([A-Za-z0-9+/=]{8,})['\"]?",
    re.IGNORECASE,
)
_PY_B64_RE: re.Pattern[str] = re.compile(
    r"b64decode\(\s*['\"]([A-Za-z0-9+/=]{8,})['\"]\s*\)",
    re.IGNORECASE,
)
_B64_TOKEN_RE: re.Pattern[str] = re.compile(r"[A-Za-z0-9+/]{8,}={0,2}")


def try_decode_base64_str(payload: str, min_len: int = 4) -> str | None:
    """Decode a base64 string into printable UTF-8 text, handling missing padding."""
    clean = payload.strip().strip("'\"")
    if len(clean) < 8:
        return None
    if len(clean) % 4 != 0:
        clean += "=" * (4 - len(clean) % 4)
    try:
        raw_bytes = base64.b64decode(clean)
        decoded = raw_bytes.decode("utf-8")
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    if len(decoded) >= min_len and all(
        c.isprintable() or c in "\n\r\t" for c in decoded
    ):
        return decoded
    return None


def extract_inline_base64(text: str) -> tuple[str | None, str | None]:
    """Extract and decode an inline base64 payload when a decoder command is present.

    Returns:
        Tuple of (raw_base64_token, decoded_text), or (None, None).
    """
    if not text or not BASE64_CMD_PATTERN.search(text):
        return None, None

    for pattern in (_ECHO_B64_RE, _HERESTRING_B64_RE, _PY_B64_RE):
        match = pattern.search(text)
        if match:
            raw = match.group(1)
            decoded = try_decode_base64_str(raw)
            if decoded is not None:
                return raw, decoded

    for candidate in _B64_TOKEN_RE.findall(text):
        decoded = try_decode_base64_str(candidate)
        if decoded is not None:
            return candidate, decoded

    return None, None


def decode_inline_base64(text: str) -> str | None:
    """Extract and decode an inline base64 payload when a decoder command is present."""
    _, decoded = extract_inline_base64(text)
    return decoded


def has_reverse_shell(text: str) -> bool:
    """Return True if text matches a known reverse-shell command pattern."""
    return bool(text) and any(p.search(text) for p in REVERSE_SHELL_PATTERNS)


def has_download_cradle(text: str) -> bool:
    """Return True if text matches a download-and-execute cradle pattern."""
    return bool(text) and any(p.search(text) for p in DOWNLOAD_CRADLE_PATTERNS)


def has_obfuscated_command(text: str) -> bool:
    """Return True if text uses shell obfuscation (hex/octal escapes, $IFS, eval $var, base64 decode)."""
    return bool(text) and bool(
        BASE64_CMD_PATTERN.search(text) or OBFUSCATED_CMD_PATTERN.search(text)
    )


def has_hidden_path(path_or_cmd: str, ignore_names: set[str] | None = None) -> bool:
    """Check whether any path component in a command or path starts with a dot."""
    if not path_or_cmd:
        return False
    ignored = ignore_names or set()
    clean = path_or_cmd.replace("\\", "/")
    try:
        tokens = shlex.split(clean)
    except ValueError:
        tokens = clean.split()

    for token in tokens:
        if "/" in token or token.startswith("."):
            for part in token.split("/"):
                if (
                    part.startswith(".")
                    and part not in (".", "..")
                    and part not in ignored
                ):
                    return True
    return False


_NON_EXEC_FILE_UTILS: frozenset[str] = frozenset(
    {
        "mktemp",
        "rm",
        "mkdir",
        "rmdir",
        "chmod",
        "chown",
        "chgrp",
        "mv",
        "cp",
        "touch",
        "stat",
        "ls",
        "find",
        "cat",
        "grep",
        "egrep",
        "fgrep",
        "sed",
        "awk",
        "echo",
        "printf",
        "test",
        "[",
        "[[",
        "logger",
        "ln",
        "readlink",
        "dirname",
        "basename",
        "head",
        "tail",
        "tee",
        "dd",
        "tar",
        "gzip",
        "gunzip",
    }
)
_WRAPPER_LAUNCHERS: frozenset[str] = frozenset(
    {
        "sudo",
        "env",
        "nohup",
        "exec",
        "setsid",
        "nice",
        "ionice",
        "timeout",
        "daemon",
    }
)
_WRAPPER_VALUE_FLAGS: frozenset[str] = frozenset(
    {"-n", "-u", "-g", "-c", "-C", "-s", "-k", "-p", "-t", "-S", "-r", "-a"}
)
_INTERPRETER_LAUNCHERS: frozenset[str] = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "ash",
        "ksh",
        "python",
        "python2",
        "python3",
        "perl",
        "ruby",
        "php",
        "node",
        "source",
        ".",
        "pam_exec.so",
    }
)
_EXEC_LAUNCHERS: frozenset[str] = (
    _WRAPPER_LAUNCHERS | _INTERPRETER_LAUNCHERS | {"start-stop-daemon", "su"}
)
_CRON_SCHED_RE: re.Pattern[str] = re.compile(
    r"^(?:(?:[\d*,/-]+\s+){5}|@(?:reboot|yearly|annually|monthly|weekly|daily|midnight|hourly)\s+)",
    re.IGNORECASE,
)
_CANDIDATE_USER_RE: re.Pattern[str] = re.compile(r"^([a-zA-Z_][a-zA-Z0-9_.-]*)\s+(.+)$")
_SSHD_NON_EXEC_RE: re.Pattern[str] = re.compile(
    r"^(?:AuthorizedKeysFile|PermitRootLogin|PermitEmptyPasswords|Subsystem|ChrootDirectory)\b",
    re.IGNORECASE,
)
_LINE_PREFIX_STRIP_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\d+\s+\d+\s+\S+\s+"),
    re.compile(r"^(?:Exec[A-Za-z]*|TryExec)\s*=\s*", re.IGNORECASE),
    re.compile(r"^AuthorizedKeysCommand\s+", re.IGNORECASE),
    re.compile(r"^[^=\n]+=\s*\([^)]*\)\s*"),
    re.compile(
        r"^-?(?:auth|account|session|password)\s+(?:\[[^\]]*\]|\S+)\s+",
        re.IGNORECASE,
    ),
)
_SUDOERS_TAG_PREFIX_RE: re.Pattern[str] = re.compile(
    r"^(?:(?:NO)?(?:PASSWD|EXEC|SETENV|LOG_INPUT|LOG_OUTPUT|MAIL|FOLLOW):\s*)+",
    re.IGNORECASE,
)
_ENV_ASSIGN_PREFIX_RE: re.Pattern[str] = re.compile(
    r"""^(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*=(?:"[^"]*"|'[^']*'|[^\s"';`]*)\s*"""
)

_TMP_ROOT_EXPR = r"(?:/tmp|/var/tmp|/dev/shm|/run/shm)"
_HOME_ROOT_EXPR = r"/home/[^/\s\"';`:>)]+"


def _build_exec_path_regexes(
    root_expr: str,
) -> tuple[
    re.Pattern[str],
    re.Pattern[str],
    re.Pattern[str],
    re.Pattern[str],
    re.Pattern[str],
]:
    redir_re = re.compile(
        rf"""(?:\d*>>?|\d*<&?\d*|&>>?)\s*(?:['"]{root_expr}/[^'"]+['"]|{root_expr}/[^\s"';`)]+)"""
    )
    ld_re = re.compile(rf"""\bLD_PRELOAD\s*=\s*['"]?({root_expr}/[^\s"';`>)]+)""")
    cat_re = re.compile(
        rf"""\bcat\s+['"]?({root_expr}/[^\s"';`|]+)['"]?\s*\|\s*(?:/usr)?(?:/s?bin/)?(?:ba|z|da|a)?sh\b"""
    )
    quoted_re = re.compile(rf"""['"]({root_expr}/[^'"]+)['"]""")
    unquoted_re = re.compile(rf"""({root_expr}/[^\s"';`:>)]+)""")
    return redir_re, ld_re, cat_re, quoted_re, unquoted_re


_TMP_EXEC_REGEXES = _build_exec_path_regexes(_TMP_ROOT_EXPR)
_HOME_EXEC_REGEXES = _build_exec_path_regexes(_HOME_ROOT_EXPR)


def _clean_trailing_punct(path: str) -> str:
    while path and path[-1] in ".,:;)":
        path = path[:-1]
    return path


def _strip_line_prefixes(line: str) -> str:
    if _CRON_SCHED_RE.match(line):
        rest_line = _CRON_SCHED_RE.sub("", line, count=1).strip()
        m_user = _CANDIDATE_USER_RE.match(rest_line)
        if m_user:
            user_tok, after_user = m_user.group(1), m_user.group(2).lstrip()
            low = user_tok.lower()
            if (
                low not in _NON_EXEC_FILE_UTILS
                and low not in _EXEC_LAUNCHERS
                and not after_user.startswith(("-", "|", ">", "<", ";", "&"))
            ):
                return after_user
        return rest_line
    for pat in _LINE_PREFIX_STRIP_RES:
        line = pat.sub("", line, count=1).strip()
    return line


def _split_shell_segments(line: str) -> list[str]:
    """Split a shell line on command separators outside single and double quotes."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and not in_single and i + 1 < n:
            buf.append(ch)
            buf.append(line[i + 1])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if line[i : i + 2] in ("||", "&&", "$("):
                segments.append("".join(buf))
                buf = []
                i += 2
                continue
            if ch in (";", "|", "\n", "`"):
                segments.append("".join(buf))
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    if buf:
        segments.append("".join(buf))
    return segments


def _match_path_token(
    tok: str,
    quoted_re: re.Pattern[str],
    unquoted_re: re.Pattern[str],
) -> str | None:
    """Return the matched target path if tok itself is a target executable path."""
    m_q = quoted_re.match(f"'{tok}'")
    if m_q:
        return _clean_trailing_punct(m_q.group(1).strip())
    m_u = unquoted_re.match(tok)
    if m_u:
        return _clean_trailing_punct(m_u.group(1).strip())
    return None


def _tokenize_segment(seg: str) -> list[str]:
    try:
        return shlex.split(seg)
    except ValueError:
        return seg.split()


def _extract_executed_path(
    text: str,
    prefixes: tuple[str, ...],
    regexes: tuple[
        re.Pattern[str],
        re.Pattern[str],
        re.Pattern[str],
        re.Pattern[str],
        re.Pattern[str],
    ],
) -> str | None:
    if not text or not any(p in text for p in prefixes):
        return None

    redir_re, ld_re, cat_re, quoted_re, unquoted_re = regexes

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or _SSHD_NON_EXEC_RE.match(line):
            continue
        is_sudoers = bool(re.match(r"^[^=\n]+=\s*\([^)]*\)", line))
        line = _strip_line_prefixes(line)
        line = redir_re.sub("", line)

        cat_pipe = cat_re.search(line)
        if cat_pipe:
            return _clean_trailing_punct(cat_pipe.group(1).strip())
        ld_match = ld_re.search(line)
        if ld_match:
            return _clean_trailing_punct(ld_match.group(1).strip())

        raw_segments = _split_shell_segments(line)
        segments: list[str] = []
        for seg in raw_segments:
            if is_sudoers and "," in seg:
                segments.extend(seg.split(","))
            else:
                segments.append(seg)

        for seg in segments:
            s = seg.strip().lstrip("(-@+!").strip()
            s = _SUDOERS_TAG_PREFIX_RE.sub("", s).strip()
            while True:
                next_s = _ENV_ASSIGN_PREFIX_RE.sub("", s, count=1).strip()
                if next_s == s:
                    break
                s = next_s
            if not s:
                continue

            m_q = quoted_re.match(s)
            if m_q:
                return m_q.group(1).strip()
            m_u = unquoted_re.match(s)
            if m_u:
                return _clean_trailing_punct(m_u.group(1).strip())

            first_tok = s.split(None, 1)[0].strip("'\"")
            cmd_name = posixpath.basename(first_tok)
            if cmd_name in _NON_EXEC_FILE_UTILS:
                continue
            if cmd_name == "su":
                tokens = _tokenize_segment(s)
                idx = 1
                while idx < len(tokens):
                    tok = tokens[idx]
                    su_cmd: str | None = None
                    if tok in ("-c", "--command") and idx + 1 < len(tokens):
                        su_cmd = tokens[idx + 1]
                        idx += 2
                    elif tok.startswith("--command="):
                        su_cmd = tok.split("=", 1)[1]
                        idx += 1
                    else:
                        idx += 1
                    if su_cmd:
                        nested = _extract_executed_path(su_cmd, prefixes, regexes)
                        if nested:
                            return nested
                continue

            if cmd_name in _WRAPPER_LAUNCHERS:
                tokens = _tokenize_segment(s)
                idx = 1
                while idx < len(tokens):
                    tok = tokens[idx]
                    if tok == "--":
                        idx += 1
                        break
                    if tok in _WRAPPER_VALUE_FLAGS:
                        idx += 2
                        continue
                    if tok.startswith("-"):
                        idx += 1
                        continue
                    if cmd_name == "env" and "=" in tok and not tok.startswith("/"):
                        idx += 1
                        continue
                    if cmd_name == "timeout" and re.fullmatch(
                        r"\d+(?:\.\d+)?[smhd]?", tok
                    ):
                        idx += 1
                        continue
                    break
                if idx < len(tokens):
                    wrapped = shlex.join(tokens[idx:])
                    nested = _extract_executed_path(wrapped, prefixes, regexes)
                    if nested:
                        return nested
                continue

            if cmd_name == "start-stop-daemon":
                tokens = _tokenize_segment(s)
                idx = 1
                while idx < len(tokens):
                    tok = tokens[idx]
                    candidate: str | None = None
                    if tok in ("--exec", "-x", "--startas", "-a") and idx + 1 < len(
                        tokens
                    ):
                        candidate = tokens[idx + 1]
                        idx += 2
                    elif tok.startswith(("--exec=", "--startas=")):
                        candidate = tok.split("=", 1)[1]
                        idx += 1
                    else:
                        idx += 1
                    if candidate:
                        matched = _match_path_token(candidate, quoted_re, unquoted_re)
                        if matched:
                            return matched
                continue

            if cmd_name in _INTERPRETER_LAUNCHERS or cmd_name.startswith("python"):
                tokens = _tokenize_segment(s)
                for idx, tok in enumerate(tokens[1:], start=1):
                    if cmd_name == "pam_exec.so":
                        if (
                            tok
                            in ("quiet", "debug", "expose_authtok", "seteuid", "stdout")
                            or "=" in tok
                        ):
                            continue
                    else:
                        if tok == "-c" or (
                            tok.startswith("-")
                            and not tok.startswith("--")
                            and tok.endswith("c")
                        ):
                            if idx + 1 < len(tokens):
                                nested = _extract_executed_path(
                                    tokens[idx + 1], prefixes, regexes
                                )
                                if nested:
                                    return nested
                            break
                        if tok in ("-m", "-e", "-r") or (
                            tok.startswith("-")
                            and not tok.startswith("--")
                            and tok.endswith("e")
                        ):
                            break
                        if tok.startswith("-"):
                            continue
                    matched = _match_path_token(tok, quoted_re, unquoted_re)
                    if matched:
                        return matched
                    break

    return None


def extract_executed_temp_path(text: str) -> str | None:
    """Extract a temp-directory executable path only when used in an execution position."""
    return _extract_executed_path(
        text,
        ("/tmp/", "/var/tmp/", "/dev/shm/", "/run/shm/"),
        _TMP_EXEC_REGEXES,
    )


def extract_executed_user_home_path(text: str) -> tuple[str, str] | None:
    """Extract (/home/<user>/<path>, <user>) only when used in an execution position."""
    matched = _extract_executed_path(text, ("/home/",), _HOME_EXEC_REGEXES)
    if not matched:
        return None
    parts = matched.split("/")
    if len(parts) >= 4 and parts[1] == "home" and parts[2] and parts[3]:
        return matched, parts[2]
    return None


def extract_user_from_path(path: str) -> str | None:
    """Extract username from /home/<user>/... or /root/... virtual paths."""
    norm = normalize_virtual_path(path)
    if norm == "/root" or norm.startswith("/root/"):
        return "root"
    if norm.startswith("/home/"):
        parts = norm.split("/")
        if len(parts) >= 3 and parts[2]:
            return parts[2]
    return None


__all__ = [
    "BASE64_CMD_PATTERN",
    "DOWNLOAD_CRADLE_PATTERNS",
    "REVERSE_SHELL_PATTERNS",
    "decode_inline_base64",
    "extract_executed_temp_path",
    "extract_executed_user_home_path",
    "extract_inline_base64",
    "extract_user_from_path",
    "has_download_cradle",
    "has_hidden_path",
    "has_obfuscated_command",
    "has_reverse_shell",
    "try_decode_base64_str",
]
