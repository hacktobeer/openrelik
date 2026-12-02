---
slug: duckdb-jsonl-to-parquet
issue: https://github.com/openrelik/openrelik/issues/174
created: 2026-12-02
by: berggren (Johan Berggren)
---
# DuckDB JSONL to Parquet conversion

## Problem

Forensic workers in OpenRelik (such as Plaso `psort`, cloud-logs, INDX, and YARA) produce newline-delimited JSON files (`*.jsonl`, `*.json_line`, `*.ndjson`) that can be large and slow to scan or transfer. Analysts who want columnar Apache Parquet outputs for downstream analysis have no built-in conversion task in OpenRelik. At the same time, `workers/duckdb` is still an unbootstrapped copy of the worker template (`TEMPLATEWORKERNAME`) and registers no usable task.

## Proposal

Clean up `workers/duckdb` from its template state and add a task (`openrelik-worker-duckdb.tasks.jsonl_to_parquet`) that converts newline-delimited JSON files (`*.jsonl`, `*.json_line`, `*.ndjson`, and `.gz`-compressed variants) to Apache Parquet using DuckDB.

- Filter compatible inputs by filename pattern, `data_type`, and `mime_type` so the task chains cleanly after workers like Plaso `psort` (`plaso:psort:json_line`).
- Preserve all columns across the full input file instead of sampling only the first few thousand rows.
- Support configurable Parquet compression (`zstd` by default, plus `snappy`, `gzip`, and `uncompressed`) and an optional flag to skip malformed JSON lines.
- Replace template stubs and placeholders across `workers/duckdb` (`app.py`, `tasks.py`, `pyproject.toml`, `Dockerfile`, `openrelik.yaml`, `README.md`, tests) and configure `worker-duckdb` to run natively in the dev stack so DuckDB works on Apple silicon without QEMU segfaults.

## Users

Analysts chaining JSON-lines outputs (such as Plaso `psort` timelines or cloud logs) into compact Parquet files for querying or export, and developers running `worker-duckdb` in the local dev stack.

## Open questions

- None.
