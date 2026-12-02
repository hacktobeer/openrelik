---
slug: duckdb-jsonl-to-parquet
issue: https://github.com/openrelik/openrelik/issues/174
created: 2026-12-02
by: berggren (Johan Berggren)
---
# Review Round 1

Date: 2026-12-02
Checks run:
- `uv run --locked pytest -ra --cov --cov-report=term-missing` in `workers/duckdb`: 29 passed, 0 warnings, 99% coverage (100% on `src/tasks.py`)
- `uv run --python 3.12 .github/scripts/check-versions.py`: 0 errors
- `uv run --python 3.12 .github/scripts/images.py check`: passed
- Manual dev-stack run: Plaso `psort` (`json_line`) chained into `openrelik-worker-duckdb.tasks.jsonl_to_parquet`

What this change does: Replaces the unbootstrapped template in `workers/duckdb` with a working `openrelik-worker-duckdb.tasks.jsonl_to_parquet` Celery task that converts plain and gzipped JSONL files to Apache Parquet using DuckDB. It cleans up the worker packaging, Dockerfile, docs, and `workers/AGENTS.md`, and removes `platform: linux/amd64` from `worker-duckdb` in `compose.yml` so it runs natively on Apple silicon. Expected load assumed: concurrent Celery tasks converting multi-hundred-MB to multi-GB forensic JSONL files (such as Plaso `psort` timelines and cloud logs) inside a single worker container.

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

## Should fix

1. **Four concurrent DuckDB processes can OOM-kill the container on large timelines** (`workers/duckdb/README.md:L25`, `compose.yml:L535`)
   - **What this is:** Both the deployment example in `README.md` and `compose.yml` start Celery with `--concurrency=4`, which forks four worker processes inside one container.
   - **Problem:** Each `duckdb.connect()` connection defaults its memory limit to 80% of container RAM and its thread pool to all host CPU cores. When four tasks convert large forensic JSONL files at the same time (with `sample_size=-1` scanning each full file), the four processes can request up to 320% of RAM and trigger Linux out-of-memory kills (`SIGKILL`), which skip Python's `except` cleanup and leave partial Parquet files behind.
   - **Fix:** Change `--concurrency=4` to `--concurrency=1` in `workers/duckdb/README.md` and `compose.yml`, matching `workers/duckdb/Dockerfile:L38` and other heavy workers (`bulkextractor`, `grep`, `timesketch`). DuckDB already parallelizes each file conversion across all CPU cores internally.
   - **If we skip it:** Operators who copy the README deploy block can hit OOM crashes and orphaned partial files whenever multiple large timelines queue at once.

2. **Multi-file failure leaves earlier Parquet files orphaned on disk** (`workers/duckdb/src/tasks.py:L179-205`)
   - **What this is:** The task loops through all compatible input files, converts each to a new Parquet file in `output_path`, and deletes `output_file.path` if that file raises an error.
   - **Problem:** If file 1 succeeds and file 2 raises `duckdb.InvalidInputException`, only file 2's partial output is removed before the exception propagates. Celery marks the task failed, so the mediator never registers file 1 in PostgreSQL, leaving a potentially multi-GB Parquet file stranded in the case directory.
   - **Fix:** In the `except Exception:` block, remove the path of every entry already in `output_files` along with `output_file.path` before re-raising, and add a unit test with `[valid.jsonl, malformed.jsonl]`.
   - **If we skip it:** Failed multi-file batches silently leak disk space in `/usr/share/openrelik/data` with no UI record for analysts to see or delete.

## Nice to have

3. **Progress counts drift when an input entry has no `path`** (`workers/duckdb/src/tasks.py:L177-209`)
   - **What this is:** The loop tracks `total_files = len(input_files)` and sends `task-progress` with `processed_files: index` after each converted file, skipping entries without a `path`.
   - **Problem:** With four inputs where the last has no `path` (the exact case in `test_jsonl_to_parquet_filtering_multiple_and_missing_path`), progress emits `1/4`, `2/4`, `3/4` and never reaches `4/4`. If the missing-path entry is first among two inputs, progress emits `2/2` after converting one file.
   - **Fix:** Filter entries that have a `path` (logging the warning for skipped ones) before setting `total_files` and looping.
   - **If we skip it:** Progress indicators show inaccurate counts on malformed input lists that lack `path`.

4. **Positive MIME-type filtering is not covered by tests** (`workers/duckdb/tests/test_tasks.py:L308-340`)
   - **What this is:** `test_jsonl_to_parquet_filtering_multiple_and_missing_path` states that it tests filtering by filename, `data_type`, and `mime_type`.
   - **Problem:** The test only passes a rejected `text/plain` file and never passes a compatible MIME type (`application/jsonl`, `application/x-ndjson`, or `application/ndjson`). Deleting `COMPATIBLE_INPUTS["mime_types"]` would not fail any test.
   - **Fix:** Add one input file with a neutral filename (such as `d.raw`) and `mime_type: "application/x-ndjson"` to that test and assert `d.raw.parquet` is produced.
   - **If we skip it:** A regression in `COMPATIBLE_INPUTS["mime_types"]` would go undetected by the test suite.

5. **Dockerfile installs test tools and runs a redundant `uv sync`** (`workers/duckdb/Dockerfile:L26-32`)
   - **What this is:** The Dockerfile runs `uv sync --locked --no-install-project --no-dev`, copies the source tree, and runs `uv sync --locked --no-dev` again.
   - **Problem:** `pyproject.toml` sets `package = false` and `default-groups = ["test"]`. In `uv`, `--no-dev` only skips a `dev` group, not `default-groups`, so `pytest`, `pytest-cov`, and `pytest-mock` are installed into the runtime image, and the second `uv sync` does nothing when `package = false`.
   - **Fix:** Replace line 26 with `RUN uv sync --locked --no-default-groups` and delete the second `RUN uv sync` step on lines 31-32.
   - **If we skip it:** The container image carries unneeded test packages and an extra build layer.

6. **Unused `default_value` key in `TASK_METADATA`** (`workers/duckdb/src/tasks.py:L69`)
   - **What this is:** The `ignore_errors` option in `TASK_METADATA` sets `"default_value": False`.
   - **Problem:** Runestone (`web/runestone/src/utils/worker.ts:L30`), Sunstone (`web/sunstone/src/components/TaskConfigForm.vue:L83`), and the server (`server/src/lib/workflow_utils.py:L119`) all read `"value"`, not `"default_value"`. Unchecked checkboxes are already `False`, so the key has no effect.
   - **Fix:** Remove `"default_value": False` (or change it to `"value": False` to match `workers/plaso/src/psort.py:L70`).
   - **If we skip it:** Dead metadata stays in `TASK_METADATA` and could mislead the next person who tries to add a default-`True` option.

Verdict: fix 1 and 2 first.
Lean: -3 lines possible.
Not checked: Live Docker build and end-to-end Plaso `psort` -> `jsonl_to_parquet` run in the dev stack (R9), and DuckDB disk-spill behavior on multi-GB files inside the container.

---

# Review Round 2

Date: 2026-12-02
Checks run:
- `uv run --locked pytest -ra --cov --cov-report=term-missing` in `workers/duckdb`: 30 passed, 0 warnings, 99% coverage (100% on `src/tasks.py`)
- `uv sync --locked --no-default-groups --dry-run` in `workers/duckdb`: verified runtime-only install removes the 7 test-group packages
- `uv run --python 3.12 .github/scripts/check-versions.py`: 0 errors
- `uv run --python 3.12 .github/scripts/images.py check`: passed

What this change does: Replaces the template stub in `workers/duckdb` with a `jsonl_to_parquet` Celery task that converts plain and gzipped JSONL files (including Plaso `psort` `json_line` outputs) to Apache Parquet using DuckDB's Python relational API. It cleans up the worker's metadata, packaging, Dockerfile, docs, and unit tests, and updates `worker-duckdb` in `compose.yml` to run natively with `--concurrency=1`.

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

No findings. Checked `workers/duckdb` (`src/app.py`, `src/tasks.py`, `tests/test_tasks.py`, `Dockerfile`, `pyproject.toml`, `uv.lock`, `openrelik.yaml`, `README.md`), `compose.yml`, `workers/AGENTS.md`, `spec.md`, and connected callers and helpers in `libs/worker-common`, `workers/plaso`, `server/src`, and `web/runestone`, assuming single-concurrency DuckDB runs on large multi-file JSONL forensic timelines and logs.

Verdict: LGTM

Not checked: Live Docker image build and end-to-end dev-stack chaining (`psort` into `jsonl_to_parquet` on Apple silicon) were not run in this read-only review pass.
