# OpenRelik Worker: DuckDB

## Description

OpenRelik worker for converting and processing structured forensic data files using DuckDB.

### Tasks

- **DuckDB: JSONL to Parquet** (`openrelik-worker-duckdb.tasks.jsonl_to_parquet`): Converts newline-delimited JSON files (`*.jsonl`, `*.json_line`, `*.ndjson`, and `.gz`-compressed variants) to Apache Parquet. Supports configurable compression (`zstd`, `snappy`, `gzip`, `uncompressed`) and an option to skip malformed JSON lines.

## Deploy

Add the configuration below to the OpenRelik `docker-compose.yml` file:

```yaml
openrelik-worker-duckdb:
    container_name: openrelik-worker-duckdb
    image: ghcr.io/openrelik/openrelik-worker-duckdb:latest
    restart: always
    environment:
      - REDIS_URL=redis://openrelik-redis:6379
      - OPENRELIK_PYDEBUG=0
    volumes:
      - ./data:/usr/share/openrelik/data
    command: "celery --app=src.app worker --task-events --concurrency=1 --loglevel=INFO -Q openrelik-worker-duckdb"
    # ports:
      # - 5678:5678 # For debugging purposes.
```

## Test

```bash
uv sync --group test
uv run pytest -s --cov=.
```
