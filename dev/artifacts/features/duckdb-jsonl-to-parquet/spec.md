---
slug: duckdb-jsonl-to-parquet
issue: https://github.com/openrelik/openrelik/issues/174
created: 2026-12-02
by: berggren (Johan Berggren)
---
# Spec: DuckDB JSONL to Parquet conversion

Implements idea.md (#174).

## Scope

- Replace the unbootstrapped template code in `workers/duckdb` with a working `jsonl_to_parquet` Celery task powered by DuckDB.
- Support plain and gzip-compressed newline-delimited JSON files (`*.jsonl`, `*.json_line`, `*.ndjson`, and `.gz` variants), including outputs piped directly from upstream workers such as Plaso `psort` (`plaso:psort:json_line`).
- Expose `compression` and `ignore_errors` options in task configuration.
- Clean up template placeholders, metadata, packaging, Dockerfile, docs, and the outdated known issue in `workers/AGENTS.md`.
- Configure `worker-duckdb` in `compose.yml` to build and run natively so DuckDB works on Apple silicon without QEMU segfaults.
- Out of scope: arbitrary SQL query execution tasks, CSV or SQLite conversion tasks, Parquet preview viewers in Runestone or Sunstone, and merging multiple input JSONL files into a single Parquet file.

## Requirements

- R1: `workers/duckdb` registers Celery task `openrelik-worker-duckdb.tasks.jsonl_to_parquet` with `TASK_METADATA` specifying `display_name`, `description`, `compatible_inputs`, and `task_config` entries `compression` (`select`) and `ignore_errors` (`checkbox`).
- R2: `jsonl_to_parquet` filters inputs with `get_input_files(pipe_result, input_files or [], filter=COMPATIBLE_INPUTS)` matching filenames `*.jsonl`, `*.json_line`, `*.ndjson`, `*.jsonl.gz`, `*.json_line.gz`, `*.ndjson.gz`; data types `*:jsonl`, `*:json_line`, `*:ndjson`; and MIME types `application/jsonl`, `application/x-ndjson`, `application/ndjson`.
- R3: Each compatible input file is converted to Apache Parquet using DuckDB's Python relational API (`conn.read_json(..., format="newline_delimited", sample_size=-1)` and `relation.write_parquet(...)`) inside a closed DuckDB connection context, avoiding SQL path interpolation and preserving columns that appear past DuckDB's default 20,480-row sample.
- R4: Output files strip trailing `.jsonl.gz`, `.json_line.gz`, `.ndjson.gz`, `.jsonl`, `.json_line`, or `.ndjson` suffixes (case-insensitive) from `display_name` before adding `.parquet`, set `data_type="openrelik:worker:duckdb:parquet"` and `source_file_id=input_file.get("id")`, and emit a `task-progress` event (`processed_files`, `total_files`) after each file.
- R5: `compression` defaults to `zstd` when unset or empty and accepts `zstd`, `snappy`, `gzip`, and `uncompressed` (case-insensitive); any other value raises `ValueError`.
- R6: Malformed JSON lines raise `duckdb.InvalidInputException` when `ignore_errors` is false (default) and are skipped when `ignore_errors` is true; if conversion fails on any file in a batch, the failing partial output and any earlier output files from that batch are removed before re-raising.
- R7: Empty JSONL files produce valid empty Parquet files; when no compatible input files remain after filtering, the task returns `output_files=[]` with a warning in `meta["warnings"]`; input entries missing `path` are skipped with a warning.
- R8: Template placeholders and unused code are cleaned up across `workers/duckdb` (`src/app.py`, `src/tasks.py`, `pyproject.toml`, `uv.lock`, `Dockerfile`, `openrelik.yaml`, `README.md`), Apache 2.0 copyright headers are present on Python source and test files, `Logger` is imported from `openrelik_common.logging`, and the obsolete DuckDB template note is removed from `workers/AGENTS.md`.
- R9: `worker-duckdb` in `compose.yml` omits `platform: linux/amd64` so it builds and runs natively on both Apple silicon (`arm64`) and x86_64 hosts, and runs with `--concurrency=1` (matching `Dockerfile` and `README.md`) so DuckDB can use container RAM and cores internally without competing across forked processes.

## Tasks

- [x] T1: Clean up `workers/duckdb/pyproject.toml` (add `duckdb>=1.3.2,<2.0.0`, replace placeholder metadata, set `package = false` and `default-groups = ["test"]`) and update `workers/duckdb/uv.lock` (R1, R8).
- [x] T2: Clean up `workers/duckdb/src/app.py` (add Apache 2.0 header, remove unused `redis_client`) and implement `jsonl_to_parquet`, `_output_display_name`, `_convert_jsonl_to_parquet`, `COMPATIBLE_INPUTS`, and `TASK_METADATA` in `workers/duckdb/src/tasks.py` using `openrelik_common.logging.Logger` (R1, R2, R3, R4, R5, R6, R7, R8).
- [x] T3: Clean up `workers/duckdb/Dockerfile` (remove stale Poetry comments and unused `curl`, install `ca-certificates`, set `CMD` to `--app=src.app` and `--loglevel=INFO`), `workers/duckdb/openrelik.yaml`, `workers/duckdb/README.md`, and remove the obsolete DuckDB template bullet in `workers/AGENTS.md` (R8).
- [x] T4: Update `worker-duckdb` in `compose.yml` to run natively without `platform: linux/amd64` (R9).
- [x] T5: Replace the placeholder test in `workers/duckdb/tests/test_tasks.py` with unit tests covering task metadata, display-name stripping, heterogeneous and late-appearing columns, gzipped inputs, compression codecs, malformed JSON handling and cleanup, empty files, input filtering, piped upstream results, and `on_task_prerun` (R1, R2, R3, R4, R5, R6, R7).
- [x] T6: Run `uv run --locked pytest -ra --cov`, `.github/scripts/check-versions.py`, `.github/scripts/images.py check`, and verify `psort` (`json_line`) chained into `jsonl_to_parquet` in the local dev stack (R1, R2, R3, R8, R9).

## Tests

- R1: `test_task_metadata_and_registration` and `test_on_task_prerun` verify task name, Celery registration, `TASK_METADATA`, and task log binding.
- R2: `test_jsonl_to_parquet_filtering_multiple_and_missing_path`, `test_jsonl_to_parquet_no_compatible_inputs`, and `test_jsonl_to_parquet_pipe_result` verify filename, `data_type`, `mime_type`, and Plaso `json_line` filtering.
- R3: `test_jsonl_to_parquet_success`, `test_jsonl_to_parquet_preserves_late_appearing_columns`, and `test_jsonl_to_parquet_gzipped_input` run real DuckDB conversions and read back Parquet rows and columns (including a column appearing after row 20,480).
- R4: `test_output_display_name` (parametrized across `.jsonl`, `.json_line`, `.ndjson`, `.gz` variants, uppercase, and edge cases) and `test_jsonl_to_parquet_success` verify output naming, `data_type`, `source_file_id`, and `task-progress` events.
- R5: `test_jsonl_to_parquet_compression_options` inspects `parquet_metadata()` codecs for all four supported codecs, and `test_jsonl_to_parquet_invalid_compression` verifies `ValueError`.
- R6: `test_jsonl_to_parquet_malformed_fails_and_cleans_up`, `test_jsonl_to_parquet_multi_file_failure_cleans_up_earlier_outputs`, `test_jsonl_to_parquet_cleanup_on_write_failure`, and `test_jsonl_to_parquet_ignore_errors` verify error propagation, batch/partial-file removal, and `ignore_errors=True`.
- R7: `test_jsonl_to_parquet_empty_file`, `test_jsonl_to_parquet_no_compatible_inputs`, and `test_jsonl_to_parquet_filtering_multiple_and_missing_path` cover empty inputs, no compatible files, and missing paths.
- R8: Verified by `.github/scripts/check-versions.py`, `.github/scripts/images.py check`, zero pytest deprecation warnings, and diff inspection.
- R9: Manual dev-stack test running `./devctl stack up -p duckdb -p plaso -b` on Apple silicon and chaining Plaso `psort` (`json_line`) into `DuckDB: JSONL to Parquet`.

## Rollout

Rebuild the `openrelik-worker-duckdb` image (`./devctl stack up -p duckdb -b` in dev; CI builds `ghcr.io/openrelik/openrelik-worker-duckdb` on merge to `main`) so the `duckdb` Python dependency and updated Dockerfile are installed. No database migration or server configuration changes are required.
