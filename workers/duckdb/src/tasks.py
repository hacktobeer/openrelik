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

import os

import duckdb
from duckdb.sqltypes import DuckDBPyType
from celery import signals
from celery.utils.log import get_task_logger
from openrelik_common import telemetry
from openrelik_common.logging import Logger
from openrelik_worker_common.file_utils import create_output_file
from openrelik_worker_common.task_utils import create_task_result, get_input_files

from .app import celery

# Task name used to register and route the task to the correct queue.
TASK_NAME = "openrelik-worker-duckdb.tasks.jsonl_to_parquet"

COMPATIBLE_INPUTS = {
    "data_types": ["*:jsonl", "*:json_line", "*:ndjson"],
    "mime_types": [
        "application/jsonl",
        "application/x-ndjson",
        "application/ndjson",
    ],
    "filenames": [
        "*.jsonl",
        "*.json_line",
        "*.ndjson",
        "*.jsonl.gz",
        "*.json_line.gz",
        "*.ndjson.gz",
    ],
}

VALID_COMPRESSIONS = ("zstd", "snappy", "gzip", "uncompressed")
DEFAULT_COMPRESSION = "zstd"

# Task metadata for registration in the core system.
TASK_METADATA = {
    "display_name": "DuckDB: JSONL to Parquet",
    "description": "Convert JSONL (newline-delimited JSON) files to Apache Parquet using DuckDB.",
    "compatible_inputs": COMPATIBLE_INPUTS,
    "task_config": [
        {
            "name": "compression",
            "label": "Parquet compression",
            "description": "Compression codec for output Parquet files (default: zstd).",
            "type": "select",
            "items": list(VALID_COMPRESSIONS),
            "required": False,
        },
        {
            "name": "ignore_errors",
            "label": "Ignore malformed JSON lines",
            "description": "Skip malformed JSON lines instead of failing the conversion.",
            "type": "checkbox",
            "value": False,
            "required": False,
        },
    ],
}

log_root = Logger()
logger = log_root.get_logger(__name__, get_task_logger(__name__))


@signals.task_prerun.connect
def on_task_prerun(sender, task_id, task, args, kwargs, **_):
    log_root.bind(
        task_id=task_id,
        task_name=task.name,
        worker_name=TASK_METADATA.get("display_name"),
    )


def _output_display_name(display_name: str | None) -> str | None:
    """Strip JSONL suffixes from an input display name before adding .parquet."""
    if not display_name:
        return None
    lower = display_name.lower()
    for suffix in (
        ".jsonl.gz",
        ".json_line.gz",
        ".ndjson.gz",
        ".jsonl",
        ".json_line",
        ".ndjson",
    ):
        if lower.endswith(suffix):
            return display_name[: -len(suffix)] or None
    return display_name


_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_UINT64_MAX = 2**64 - 1


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _has_unnamed_struct(dtype: DuckDBPyType) -> bool:
    """Return True if dtype is or contains a struct with an empty field name."""
    if dtype.id == "struct":
        return any(
            field_name == "" or _has_unnamed_struct(field_type)
            for field_name, field_type in dtype.children
        )
    if dtype.id in ("list", "map"):
        return any(_has_unnamed_struct(child) for _, child in dtype.children)
    return False


def _find_hugeint_paths(
    dtype: DuckDBPyType, prefix: tuple[str, ...]
) -> list[tuple[str, ...]]:
    """Return field paths for HUGEINT/UHUGEINT columns and nested struct fields."""
    if dtype.id in ("hugeint", "uhugeint"):
        return [prefix]
    if dtype.id == "struct":
        paths = []
        for field_name, field_type in dtype.children:
            paths.extend(_find_hugeint_paths(field_type, (*prefix, field_name)))
        return paths
    return []


def _narrow_hugeint_type(min_val: int | None, max_val: int | None) -> str:
    """Pick the narrowest exact Parquet-supported SQL type for a HUGEINT range."""
    if min_val is None or max_val is None:
        return "BIGINT"
    if _INT64_MIN <= min_val and max_val <= _INT64_MAX:
        return "BIGINT"
    if 0 <= min_val and max_val <= _UINT64_MAX:
        return "UBIGINT"
    return "DECIMAL(38, 0)"


def _is_json_type(dtype: DuckDBPyType) -> bool:
    """Return True if dtype is DuckDB's JSON logical type."""
    return str(dtype) == "JSON"


def _has_json_type(dtype: DuckDBPyType) -> bool:
    """Return True if dtype is or contains DuckDB's JSON logical type."""
    if _is_json_type(dtype):
        return True
    if dtype.id in ("struct", "list", "map"):
        return any(_has_json_type(child) for _, child in dtype.children)
    return False


def _rewrite_type(
    dtype: DuckDBPyType,
    prefix: tuple[str, ...],
    replacements: dict[tuple[str, ...], str],
) -> str:
    """Build a DuckDB SQL type string with HUGEINT and JSON leaves rewritten."""
    if prefix in replacements:
        return replacements[prefix]
    if _is_json_type(dtype):
        return "VARCHAR"
    if dtype.id == "struct":
        fields = ", ".join(
            f"{_quote_ident(field_name)} {_rewrite_type(field_type, (*prefix, field_name), replacements)}"
            for field_name, field_type in dtype.children
        )
        return f"STRUCT({fields})"
    if dtype.id == "list":
        ((_, child_type),) = dtype.children
        return f"{_rewrite_type(child_type, (), {})}[]"
    if dtype.id == "map":
        (_, key_type), (_, val_type) = dtype.children
        return (
            f"MAP({_rewrite_type(key_type, (), {})}, "
            f"{_rewrite_type(val_type, (), {})})"
        )
    return str(dtype)


def _parquet_select_expressions(
    conn: duckdb.DuckDBPyConnection,
    relation: duckdb.DuckDBPyRelation,
) -> list[str] | None:
    """Return SELECT expressions for Parquet-safe column types, or None.

    Rewrites two DuckDB JSON-sniffer types that break Parquet consumers:
    - HUGEINT/UHUGEINT (from mixed-sign integers such as pre/post-1970 Plaso
      timestamps), which Parquet lacks natively and DuckDB silently casts to
      lossy Float64, narrowed to BIGINT, UBIGINT, or DECIMAL(38, 0).
    - JSON (from mixed-type or all-null columns), which DuckDB tags with
      Parquet JsonType() and ClickHouse's Parquet reader rejects on non-object
      JSON values, cast to VARCHAR (unquoting top-level JSON string scalars).

    Uses conn.execute over the existing relation instead of relation.aggregate/
    select so DuckDB does not trigger redundant full-file schema detection.
    """
    hugeint_paths: list[tuple[str, ...]] = []
    json_cols: set[str] = set()
    unnamed_json_cols: set[str] = set()
    for col_name, col_type in zip(relation.columns, relation.types):
        if _has_unnamed_struct(col_type):
            if _has_json_type(col_type):
                unnamed_json_cols.add(col_name)
            continue
        hugeint_paths.extend(_find_hugeint_paths(col_type, (col_name,)))
        if _has_json_type(col_type):
            json_cols.add(col_name)

    if not hugeint_paths and not json_cols and not unnamed_json_cols:
        return None

    replacements: dict[tuple[str, ...], str] = {}
    if hugeint_paths:
        agg_exprs = []
        for path in hugeint_paths:
            expr = "_src." + ".".join(_quote_ident(part) for part in path)
            agg_exprs.append(f"MIN({expr})")
            agg_exprs.append(f"MAX({expr})")

        bounds = conn.execute(
            f"SELECT {', '.join(agg_exprs)} FROM relation AS _src"
        ).fetchone()
        replacements = {
            path: _narrow_hugeint_type(bounds[i * 2], bounds[i * 2 + 1])
            for i, path in enumerate(hugeint_paths)
        }

    cols_to_rewrite = {path[0] for path in replacements} | json_cols
    select_exprs = []
    for col_name, col_type in zip(relation.columns, relation.types):
        quoted = _quote_ident(col_name)
        if _is_json_type(col_type):
            select_exprs.append(
                f"CASE WHEN json_type(_src.{quoted}) = 'VARCHAR' "
                f"THEN json_extract_string(_src.{quoted}, '$') "
                f"ELSE CAST(_src.{quoted} AS VARCHAR) END AS {quoted}"
            )
        elif col_name in unnamed_json_cols:
            select_exprs.append(f"CAST(to_json(_src.{quoted}) AS VARCHAR) AS {quoted}")
        elif col_name in cols_to_rewrite:
            target_type = _rewrite_type(col_type, (col_name,), replacements)
            select_exprs.append(f"CAST(_src.{quoted} AS {target_type}) AS {quoted}")
        else:
            select_exprs.append(f"_src.{quoted}")

    return select_exprs


def _is_collapsed_json_map(relation: duckdb.DuckDBPyRelation) -> bool:
    """Return True when DuckDB collapsed top-level JSON objects into a json MAP."""
    return relation.columns == ["json"] and relation.types[0].id == "map"


def _convert_jsonl_to_parquet(
    input_path: str,
    output_path: str,
    compression: str = DEFAULT_COMPRESSION,
    ignore_errors: bool = False,
) -> None:
    """Convert a newline-delimited JSON file to Parquet using DuckDB.

    Uses sample_size=-1 so late-appearing fields across the file are preserved
    in the inferred Parquet schema rather than dropped after the default sample.
    Probes DuckDB's default sample first so sparse or wide (>200 key) files that
    collapse into a single json MAP jump straight to map_inference_threshold=-1
    without scanning the full file twice, while keeping nested MAP inference on
    normal files and still retrying if a collapse only appears past the sample.
    """
    if compression not in VALID_COMPRESSIONS:
        raise ValueError(
            f"Unsupported Parquet compression '{compression}'. "
            f"Expected one of: {', '.join(VALID_COMPRESSIONS)}."
        )
    with duckdb.connect() as conn:
        relation = conn.read_json(
            input_path,
            format="newline_delimited",
            ignore_errors=ignore_errors,
        )
        if not _is_collapsed_json_map(relation):
            relation = conn.read_json(
                input_path,
                format="newline_delimited",
                sample_size=-1,
                ignore_errors=ignore_errors,
            )
        if _is_collapsed_json_map(relation):
            relation = conn.read_json(
                input_path,
                format="newline_delimited",
                sample_size=-1,
                map_inference_threshold=-1,
                ignore_errors=ignore_errors,
            )
        select_exprs = _parquet_select_expressions(conn, relation)
        if select_exprs is None:
            relation.write_parquet(output_path, compression=compression)
        else:
            conn.execute(
                f"COPY (SELECT {', '.join(select_exprs)} FROM relation AS _src) "
                f"TO ? (FORMAT PARQUET, COMPRESSION {compression})",
                [output_path],
            )


@celery.task(bind=True, name=TASK_NAME, metadata=TASK_METADATA)
def jsonl_to_parquet(
    self,
    pipe_result: str | None = None,
    input_files: list | None = None,
    output_path: str | None = None,
    workflow_id: str | None = None,
    task_config: dict | None = None,
) -> str:
    """Convert JSONL input files to Apache Parquet using DuckDB.

    Args:
        pipe_result: Base64-encoded result from the previous Celery task, if any.
        input_files: List of input file dictionaries (unused if pipe_result exists).
        output_path: Path to the output directory.
        workflow_id: ID of the workflow.
        task_config: User configuration for the task.

    Returns:
        Base64-encoded dictionary containing task results.
    """
    log_root.bind(workflow_id=workflow_id)
    logger.info(f"Starting {TASK_NAME} for workflow {workflow_id}")

    input_files = get_input_files(
        pipe_result, input_files or [], filter=COMPATIBLE_INPUTS
    )
    task_config = task_config or {}

    telemetry.add_attribute_to_current_span("input_files", input_files)
    telemetry.add_attribute_to_current_span("task_config", task_config)
    telemetry.add_attribute_to_current_span("workflow_id", workflow_id)

    compression = (task_config.get("compression") or DEFAULT_COMPRESSION).lower()
    if compression not in VALID_COMPRESSIONS:
        raise ValueError(
            f"Unsupported Parquet compression '{compression}'. "
            f"Expected one of: {', '.join(VALID_COMPRESSIONS)}."
        )
    ignore_errors = bool(task_config.get("ignore_errors", False))

    if not input_files:
        logger.warning("No compatible JSONL input files provided.")
        return create_task_result(
            output_files=[],
            workflow_id=workflow_id,
            meta={"warnings": "No compatible JSONL input files provided."},
        )

    valid_input_files = []
    for input_file in input_files:
        if not input_file.get("path"):
            logger.warning(f"Skipping input file with no path: {input_file}")
            continue
        valid_input_files.append(input_file)

    output_files = []
    total_files = len(valid_input_files)

    for index, input_file in enumerate(valid_input_files, start=1):
        input_file_path = input_file["path"]

        output_file = create_output_file(
            output_path,
            display_name=_output_display_name(input_file.get("display_name")),
            extension="parquet",
            data_type="openrelik:worker:duckdb:parquet",
            source_file_id=input_file.get("id"),
        )

        try:
            _convert_jsonl_to_parquet(
                input_path=input_file_path,
                output_path=output_file.path,
                compression=compression,
                ignore_errors=ignore_errors,
            )
        except Exception:
            for path in [*(f["path"] for f in output_files), output_file.path]:
                if os.path.exists(path):
                    os.remove(path)
            raise

        output_files.append(output_file.to_dict())
        self.send_event(
            "task-progress",
            data={"processed_files": index, "total_files": total_files},
        )

    return create_task_result(
        output_files=output_files,
        workflow_id=workflow_id,
        meta={
            "compression": compression,
            "converted_files": len(output_files),
        },
    )
