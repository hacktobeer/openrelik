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


def _convert_jsonl_to_parquet(
    input_path: str,
    output_path: str,
    compression: str = DEFAULT_COMPRESSION,
    ignore_errors: bool = False,
) -> None:
    """Convert a newline-delimited JSON file to Parquet using DuckDB.

    Uses sample_size=-1 so late-appearing fields across the file are preserved
    in the inferred Parquet schema rather than dropped after the default sample.
    """
    with duckdb.connect() as conn:
        relation = conn.read_json(
            input_path,
            format="newline_delimited",
            sample_size=-1,
            ignore_errors=ignore_errors,
        )
        relation.write_parquet(output_path, compression=compression)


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
