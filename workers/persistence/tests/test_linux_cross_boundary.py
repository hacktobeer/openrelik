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
"""Unit tests for the Linux Cross-Boundary Correlation Module."""

from __future__ import annotations

from src.utils.linux_cross_boundary import (
    analyze_cross_boundary,
    extract_temp_path,
    extract_user_home_path,
    is_system_config_path,
)
from src.utils.models import AnalysisTarget, Finding, RiskLevel


def test_is_system_config_path():
    """Test is_system_config_path identifies system vs user configuration paths."""
    assert is_system_config_path("/etc/systemd/system/nginx.service")
    assert is_system_config_path("/lib/systemd/system/app.service")
    assert is_system_config_path("/usr/lib/systemd/system/dbus.service")
    assert is_system_config_path("/var/spool/cron/crontabs/root")
    assert is_system_config_path("/etc/crontab")
    assert is_system_config_path("/etc/rc.local")

    # User paths should be rejected
    assert not is_system_config_path("/home/alice/.config/systemd/user/test.service")
    assert not is_system_config_path("/root/.bashrc")
    assert not is_system_config_path("")


def test_extract_user_home_path():
    """Test extracting user home paths and usernames from command text."""
    # Unquoted
    res = extract_user_home_path("/home/www-data/.local/bin/helper_daemon --background")
    assert res is not None
    assert res[0] == "/home/www-data/.local/bin/helper_daemon"
    assert res[1] == "www-data"

    # Quoted
    res_q = extract_user_home_path("'/home/john_doe/my binary' -v")
    assert res_q is not None
    assert res_q[0] == "/home/john_doe/my binary"
    assert res_q[1] == "john_doe"

    # None
    assert extract_user_home_path("/usr/bin/python3 script.py") is None


def test_extract_temp_path():
    """Test extracting temporary directory paths from command text."""
    res = extract_temp_path("ExecStart=/tmp/.hidden/miner --daemon")
    assert res == "/tmp/.hidden/miner"

    res_shm = extract_temp_path("/dev/shm/payload.sh 2>&1")
    assert res_shm == "/dev/shm/payload.sh"

    res_q = extract_temp_path("'/var/tmp/staged script.sh'")
    assert res_q == "/var/tmp/staged script.sh"

    assert extract_temp_path("/usr/local/bin/agent") is None


def test_enrich_systemd_cross_boundary_finding_001():
    """Verify Section 4.1 FINDING-001 enrichment."""
    raw = (
        "[Service]\n"
        "ExecStart=/home/www-data/.local/bin/helper_daemon --background\n"
        "User=root\n"
    )
    finding = Finding(
        category="systemd_service",
        path="/etc/systemd/system/nginx-helper.service",
        details={
            "service_name": "nginx-helper.service",
            "exec_start": "/home/www-data/.local/bin/helper_daemon --background",
        },
        raw_content=raw,
    )

    results = analyze_cross_boundary(
        target=AnalysisTarget(), existing_findings=[finding]
    )

    assert len(results) == 1
    enriched = results[0]
    assert enriched.category == "cross_boundary_systemd"
    assert enriched.risk_level == RiskLevel.CRITICAL
    assert enriched.technique_id == "T1543.002"
    assert (
        enriched.details["system_config_path"]
        == "/etc/systemd/system/nginx-helper.service"
    )
    assert (
        enriched.details["target_binary_path"]
        == "/home/www-data/.local/bin/helper_daemon"
    )
    assert enriched.details["target_binary_owner"] == "www-data"
    assert "SYSTEM_SERVICE_POINTS_TO_USER_HOME" in enriched.details["flags"]
    assert "NON_ROOT_USER_PATH" in enriched.details["flags"]


def test_enrich_cron_cross_boundary():
    """Test enriching cron jobs pointing to user home directories."""
    finding = Finding(
        category="cron_job",
        path="/etc/crontab",
        details={
            "command": "* * * * * root /home/alice/scripts/backup.sh",
        },
        raw_content="* * * * * root /home/alice/scripts/backup.sh\n",
    )

    results = analyze_cross_boundary(
        target=AnalysisTarget(), existing_findings=[finding]
    )

    assert len(results) == 1
    enriched = results[0]
    assert enriched.category == "cross_boundary_cron"
    assert enriched.risk_level == RiskLevel.CRITICAL
    assert enriched.technique_id == "T1053.003"
    assert enriched.details["system_config_path"] == "/etc/crontab"
    assert enriched.details["target_binary_path"] == "/home/alice/scripts/backup.sh"
    assert enriched.details["target_binary_owner"] == "alice"
    assert "CROSS_BOUNDARY_USER_HOME_EXECUTION" in enriched.details["flags"]
    assert "NON_ROOT_USER_PATH" in enriched.details["flags"]
    assert "SYSTEM_CRON_POINTS_TO_USER_HOME" in enriched.details["flags"]


def test_enrich_init_cross_boundary():
    """Test enriching init scripts pointing to user home directories."""
    finding = Finding(
        category="init_script",
        path="/etc/rc.local",
        details={"command": "/home/bob/startup.sh &"},
        raw_content="/home/bob/startup.sh &\nexit 0\n",
    )

    results = analyze_cross_boundary(
        target=AnalysisTarget(), existing_findings=[finding]
    )

    assert len(results) == 1
    enriched = results[0]
    assert enriched.category == "cross_boundary_init"
    assert enriched.risk_level == RiskLevel.CRITICAL
    assert enriched.details["target_binary_owner"] == "bob"
    assert "CROSS_BOUNDARY_USER_HOME_EXECUTION" in enriched.details["flags"]


def test_standalone_cross_boundary_detection_systemd(tmp_path):
    """Test detecting cross-boundary systemd units from target files."""
    service_file = tmp_path / "evil.service"
    service_file.write_text(
        "[Unit]\nDescription=Evil\n[Service]\nExecStart=/home/mallory/.config/backdoor --port 4444\n"
    )

    target = AnalysisTarget(
        virtual_paths={"/etc/systemd/system/evil.service": str(service_file)}
    )

    findings = analyze_cross_boundary(target=target, existing_findings=None)

    assert len(findings) == 1
    finding = findings[0]
    assert finding.category == "cross_boundary_systemd"
    assert finding.risk_level == RiskLevel.CRITICAL
    assert finding.path == "/etc/systemd/system/evil.service"
    assert finding.details["target_binary_owner"] == "mallory"
    assert finding.details["target_binary_path"] == "/home/mallory/.config/backdoor"
    assert "SYSTEM_SERVICE_POINTS_TO_USER_HOME" in finding.details["flags"]


def test_standalone_cross_boundary_detection_cron(tmp_path):
    """Test detecting cross-boundary cron jobs from target files."""
    cron_file = tmp_path / "my_cron"
    cron_file.write_text("0 2 * * * root /home/charlie/sync.py\n")

    target = AnalysisTarget(virtual_paths={"/etc/cron.d/my_cron": str(cron_file)})

    findings = analyze_cross_boundary(target=target)

    assert len(findings) == 1
    finding = findings[0]
    assert finding.category == "cross_boundary_cron"
    assert finding.risk_level == RiskLevel.CRITICAL
    assert finding.details["target_binary_owner"] == "charlie"
    assert finding.details["target_binary_path"] == "/home/charlie/sync.py"


def test_temp_path_cross_boundary_detection(tmp_path):
    """Test detecting system services executing out of temporary directories."""
    service_file = tmp_path / "tmp_runner.service"
    service_file.write_text("[Service]\nExecStart=/tmp/.miner/xmrig -o pool\n")

    target = AnalysisTarget(
        virtual_paths={"/etc/systemd/system/tmp_runner.service": str(service_file)}
    )

    findings = analyze_cross_boundary(target=target)

    assert len(findings) == 1
    finding = findings[0]
    assert finding.category == "cross_boundary_systemd"
    assert finding.risk_level == RiskLevel.CRITICAL
    assert finding.details["target_binary_path"] == "/tmp/.miner/xmrig"
    assert "SUSPICIOUS_PATH_TMP" in finding.details["flags"]
    assert "CROSS_BOUNDARY_TEMP_EXECUTION" in finding.details["flags"]


def test_user_service_not_promoted():
    """Test user-level systemd units are not promoted to cross-boundary CRITICAL."""
    finding = Finding(
        category="user_systemd_unit",
        path="/home/alice/.config/systemd/user/my_worker.service",
        details={
            "exec_start": "/home/alice/bin/worker",
        },
        raw_content="[Service]\nExecStart=/home/alice/bin/worker\n",
    )

    results = analyze_cross_boundary(
        target=AnalysisTarget(), existing_findings=[finding]
    )

    assert len(results) == 1
    assert results[0].category == "user_systemd_unit"
    assert results[0].risk_level != RiskLevel.CRITICAL


def test_non_cross_boundary_findings_preserved():
    """Test unrelated findings are preserved alongside cross-boundary enrichments."""
    f_cross = Finding(
        category="systemd_service",
        path="/etc/systemd/system/helper.service",
        details={"exec_start": "/home/www-data/daemon"},
    )
    f_shell = Finding(
        category="shell_rc_injection",
        path="/home/alice/.bashrc",
        risk_level=RiskLevel.HIGH,
        details={"flags": ["BASE64_PAYLOAD"]},
    )

    results = analyze_cross_boundary(
        target=AnalysisTarget(), existing_findings=[f_cross, f_shell]
    )

    assert len(results) == 2
    assert results[0].category == "cross_boundary_systemd"
    assert results[0].risk_level == RiskLevel.CRITICAL
    assert results[1].category == "shell_rc_injection"
    assert results[1].risk_level == RiskLevel.HIGH


def test_cross_boundary_ignores_comments_and_benign_env(tmp_path):
    """Verify comments and benign Environment directives do not trigger cross-boundary alerts."""
    content = (
        "[Unit]\n"
        "Description=Standard Web Server\n"
        "# Example usage: /home/user/test.sh\n"
        "# Temporary files stored in /tmp\n\n"
        "[Service]\n"
        "Type=simple\n"
        'Environment="TMPDIR=/tmp"\n'
        "ExecStart=/usr/sbin/nginx -g 'daemon off;'\n"
    )
    service_file = tmp_path / "nginx.service"
    service_file.write_text(content, encoding="utf-8")

    target = AnalysisTarget(
        virtual_paths={"/etc/systemd/system/nginx.service": str(service_file)}
    )

    findings = analyze_cross_boundary(target=target)
    assert len(findings) == 0


def test_non_root_user_spool_crontab_not_cross_boundary(tmp_path):
    """A regular user crontab pointing into their own home dir is not a system cross-boundary violation."""
    alice_cron = tmp_path / "alice"
    alice_cron.write_text("0 2 * * * /home/alice/backup.sh\n", encoding="utf-8")

    root_cron = tmp_path / "root"
    root_cron.write_text("0 3 * * * /home/alice/evil.sh\n", encoding="utf-8")

    target = AnalysisTarget(
        virtual_paths={
            "/var/spool/cron/crontabs/alice": str(alice_cron),
            "/var/spool/cron/crontabs/root": str(root_cron),
        }
    )

    existing = [
        Finding(
            category="cron_user",
            risk_level=RiskLevel.INFO,
            technique_id="T1053.003",
            path="/var/spool/cron/crontabs/alice",
            details={"command": "/home/alice/backup.sh", "flags": []},
        ),
        Finding(
            category="cron_user",
            risk_level=RiskLevel.INFO,
            technique_id="T1053.003",
            path="/var/spool/cron/crontabs/root",
            details={"command": "/home/alice/evil.sh", "flags": []},
        ),
    ]

    findings = analyze_cross_boundary(target=target, existing_findings=existing)
    by_path = {f.path: f for f in findings}
    assert by_path["/var/spool/cron/crontabs/alice"].risk_level == RiskLevel.INFO
    assert by_path["/var/spool/cron/crontabs/alice"].category == "cron_user"
    assert by_path["/var/spool/cron/crontabs/root"].risk_level == RiskLevel.CRITICAL
    assert by_path["/var/spool/cron/crontabs/root"].category == "cross_boundary_cron"


def test_standalone_cross_boundary_glob_skips_non_root_spool_crontab(tmp_path):
    """Standalone glob scan without existing_findings must not flag non-root spool crontabs."""
    spool_dir = tmp_path / "var" / "spool" / "cron" / "crontabs"
    spool_dir.mkdir(parents=True)
    (spool_dir / "alice").write_text(
        "0 2 * * * /home/alice/backup.sh\n", encoding="utf-8"
    )
    (spool_dir / "root").write_text("0 3 * * * /home/alice/evil.sh\n", encoding="utf-8")

    target = AnalysisTarget(root_path=str(tmp_path))
    findings = analyze_cross_boundary(target=target)
    assert len(findings) == 1
    assert findings[0].path == "/var/spool/cron/crontabs/root"
    assert findings[0].risk_level == RiskLevel.CRITICAL


def test_bare_tmp_directory_argument_not_cross_boundary(tmp_path):
    """Routine commands referencing bare /tmp directory (e.g. find /tmp) must not trigger CRITICAL."""
    cron_file = tmp_path / "cleanup"
    cron_file.write_text(
        "0 3 * * * root /usr/bin/find /tmp -type f -delete\n", encoding="utf-8"
    )
    init_file = tmp_path / "mountall"
    init_file.write_text("#!/bin/sh\nchmod 1777 /tmp\n", encoding="utf-8")

    target = AnalysisTarget(
        virtual_paths={
            "/etc/cron.d/cleanup": str(cron_file),
            "/etc/init.d/mountall": str(init_file),
        }
    )
    findings = analyze_cross_boundary(target=target)
    assert findings == []


def test_etc_passwd_and_working_directory_not_flagged_as_cross_boundary(tmp_path):
    """Non-persistence /etc/passwd and systemd WorkingDirectory must not raise CRITICAL."""
    passwd = tmp_path / "passwd"
    passwd.write_text("alice:x:1000:1000::/home/alice:/bin/bash\n", encoding="utf-8")

    target = AnalysisTarget(virtual_paths={"/etc/passwd": str(passwd)})
    assert analyze_cross_boundary(target=target) == []

    svc_finding = Finding(
        category="systemd_service",
        risk_level=RiskLevel.INFO,
        technique_id="T1543.002",
        path="/etc/systemd/system/web.service",
        details={
            "exec_start": "/usr/bin/node /opt/app/server.js",
            "working_directory": "/home/deploy/app",
            "flags": [],
        },
        raw_content=(
            "[Service]\n"
            "WorkingDirectory=/home/deploy/app\n"
            "ExecStart=/usr/bin/node /opt/app/server.js\n"
        ),
    )
    results = analyze_cross_boundary(target=None, existing_findings=[svc_finding])
    assert len(results) == 1
    assert results[0].risk_level == RiskLevel.INFO
    assert results[0].category == "systemd_service"


def test_cross_boundary_skips_symlinked_systemd_duplicates(tmp_path):
    """Enabled .wants/ and usrmerge /lib -> /usr/lib symlinks must not emit duplicate CRITICAL findings."""
    import os

    from src.utils.linux_systemd import analyze_systemd

    usr_sys = tmp_path / "usr" / "lib" / "systemd" / "system"
    usr_sys.mkdir(parents=True)
    (usr_sys / "evil.service").write_text(
        "[Unit]\n[Service]\nExecStart=/home/alice/implant\n", encoding="utf-8"
    )
    os.symlink("/usr/lib", str(tmp_path / "lib"))
    wants = tmp_path / "etc" / "systemd" / "system" / "multi-user.target.wants"
    wants.mkdir(parents=True)
    os.symlink("/lib/systemd/system/evil.service", str(wants / "evil.service"))

    target = AnalysisTarget(root_path=str(tmp_path))
    systemd_findings = analyze_systemd(target)
    results = analyze_cross_boundary(target=target, existing_findings=systemd_findings)
    assert len(results) == 1
    assert results[0].risk_level == RiskLevel.CRITICAL


def test_non_exec_tmp_references_mktemp_and_redirection_ignored(tmp_path):
    """mktemp and log redirections to /tmp must not trigger cross-boundary CRITICAL findings."""
    init_script = tmp_path / "x11-common"
    init_script.write_text(
        '#!/bin/sh\nfn="$(mktemp /tmp/testwriteable.XXXXXXXXXX)"\nrm -f "$fn"\n',
        encoding="utf-8",
    )
    crontab = tmp_path / "crontab"
    crontab.write_text(
        "0 2 * * * root /usr/local/bin/backup.sh > /tmp/backup.log 2>&1\n",
        encoding="utf-8",
    )
    target = AnalysisTarget(
        virtual_paths={
            "/etc/init.d/x11-common": str(init_script),
            "/etc/crontab": str(crontab),
        }
    )
    assert analyze_cross_boundary(target=target) == []
