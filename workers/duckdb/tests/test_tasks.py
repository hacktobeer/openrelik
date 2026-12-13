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

import base64
from decimal import Decimal
import gzip
import json
from unittest import mock

import duckdb
import pytest
from openrelik_worker_common.task_utils import create_task_result

from src import tasks
from src.app import celery


def _decode_task_result(encoded: str) -> dict:
    return json.loads(base64.b64decode(encoded.encode("utf-8")).decode("utf-8"))


def test_task_metadata_and_registration():
    """Task name, metadata, and Celery registration match worker conventions."""
    assert tasks.TASK_NAME == "openrelik-worker-duckdb.tasks.jsonl_to_parquet"
    assert tasks.TASK_NAME in celery.tasks
    assert tasks.TASK_METADATA["compatible_inputs"] == tasks.COMPATIBLE_INPUTS
    config_names = [item["name"] for item in tasks.TASK_METADATA["task_config"]]
    assert config_names == ["compression", "ignore_errors"]


@pytest.mark.parametrize(
    "input_name,expected",
    [
        ("events.jsonl", "events"),
        ("events.JSONL", "events"),
        ("artifact_disk.dd.plaso.json_line", "artifact_disk.dd.plaso"),
        ("artifact_disk.dd.plaso.json_line.gz", "artifact_disk.dd.plaso"),
        ("events.ndjson", "events"),
        ("events.jsonl.gz", "events"),
        ("events.ndjson.gz", "events"),
        ("logs.2026-01.jsonl", "logs.2026-01"),
        ("events.log", "events.log"),
        (".jsonl", None),
        (None, None),
        ("", None),
    ],
)
def test_output_display_name(input_name, expected):
    """Strip known JSONL suffixes while preserving unrelated dots and names."""
    assert tasks._output_display_name(input_name) == expected


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_success(mock_telemetry, tmp_path):
    """Convert heterogeneous JSONL with nested fields and verify Parquet output."""
    input_file = tmp_path / "events.jsonl"
    input_file.write_text(
        '{"id": 1, "message": "login", "meta": {"user": "alice"}}\n'
        '{"id": 2, "message": "logout", "extra": true}\n',
        encoding="utf-8",
    )
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event") as mock_send_event:
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[
                {
                    "id": 42,
                    "path": str(input_file),
                    "display_name": "events.jsonl",
                    "data_type": "plaso:psort:jsonl",
                }
            ],
            output_path=str(output_dir),
            workflow_id="wf-1",
        )

    result = _decode_task_result(encoded)
    assert result["workflow_id"] == "wf-1"
    assert result["meta"] == {"compression": "zstd", "converted_files": 1}
    assert len(result["output_files"]) == 1

    out_meta = result["output_files"][0]
    assert out_meta["display_name"] == "events.parquet"
    assert out_meta["extension"] == ".parquet"
    assert out_meta["data_type"] == "openrelik:worker:duckdb:parquet"
    assert out_meta["source_file_id"] == 42

    with duckdb.connect() as conn:
        rel = conn.read_parquet(out_meta["path"])
        assert set(rel.columns) == {"id", "message", "meta", "extra"}
        rows = conn.execute(
            "SELECT id, message, meta, extra FROM read_parquet(?) ORDER BY id",
            [out_meta["path"]],
        ).fetchall()
        assert rows == [
            (1, "login", {"user": "alice"}, None),
            (2, "logout", None, True),
        ]

    mock_send_event.assert_called_once_with(
        "task-progress", data={"processed_files": 1, "total_files": 1}
    )
    assert mock_telemetry.add_attribute_to_current_span.call_count == 3


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_preserves_late_appearing_columns(mock_telemetry, tmp_path):
    """Columns appearing past DuckDB's default 20,480-row sample are preserved."""
    input_file = tmp_path / "large.jsonl"
    with open(input_file, "w", encoding="utf-8") as fh:
        for i in range(21000):
            if i == 20900:
                fh.write(f'{{"row_id": {i}, "late_field": "evidence"}}\n')
            else:
                fh.write(f'{{"row_id": {i}}}\n')

    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "large.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-late",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        rel = conn.read_parquet(out_path)
        assert "late_field" in rel.columns
        found = conn.execute(
            "SELECT row_id, late_field FROM read_parquet(?) WHERE late_field IS NOT NULL",
            [out_path],
        ).fetchall()
        assert found == [(20900, "evidence")]


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_gzipped_input(mock_telemetry, tmp_path):
    """Convert gzip-compressed JSONL files transparently."""
    input_file = tmp_path / "compressed.jsonl.gz"
    with gzip.open(input_file, "wt", encoding="utf-8") as fh:
        fh.write('{"k": "v1"}\n{"k": "v2"}\n')
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "compressed.jsonl.gz"}],
            output_path=str(output_dir),
            workflow_id="wf-gz",
        )

    out_meta = _decode_task_result(encoded)["output_files"][0]
    assert out_meta["display_name"] == "compressed.parquet"
    with duckdb.connect() as conn:
        rows = conn.read_parquet(out_meta["path"]).fetchall()
        assert rows == [("v1",), ("v2",)]


@pytest.mark.parametrize("compression", tasks.VALID_COMPRESSIONS)
@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_compression_options(mock_telemetry, tmp_path, compression):
    """Each supported compression codec produces a readable Parquet file."""
    input_file = tmp_path / "sample.jsonl"
    input_file.write_text('{"value": 123}\n', encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "sample.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-comp",
            task_config={"compression": compression},
        )

    result = _decode_task_result(encoded)
    assert result["meta"]["compression"] == compression
    out_path = result["output_files"][0]["path"]
    with duckdb.connect() as conn:
        assert conn.read_parquet(out_path).fetchall() == [(123,)]
        codecs = {
            row[0].lower()
            for row in conn.execute(
                "SELECT compression FROM parquet_metadata(?)", [out_path]
            ).fetchall()
        }
        assert codecs == {compression}


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_invalid_compression(mock_telemetry, tmp_path):
    """Reject unsupported compression codecs."""
    input_file = tmp_path / "sample.jsonl"
    input_file.write_text('{"a": 1}\n', encoding="utf-8")

    with pytest.raises(ValueError, match="Unsupported Parquet compression 'lzma'"):
        tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "sample.jsonl"}],
            output_path=str(tmp_path),
            workflow_id="wf-bad-comp",
            task_config={"compression": "lzma"},
        )


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_malformed_fails_and_cleans_up(mock_telemetry, tmp_path):
    """Malformed JSON fails by default and removes any partial output file."""
    input_file = tmp_path / "malformed.jsonl"
    input_file.write_text('{"a": 1}\nnot valid json\n{"a": 2}\n', encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with pytest.raises(duckdb.InvalidInputException):
        tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "malformed.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-bad",
        )

    assert list(output_dir.iterdir()) == []


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_multi_file_failure_cleans_up_earlier_outputs(
    mock_telemetry, tmp_path
):
    """A failure on a later file removes Parquet files already written in the batch."""
    valid_file = tmp_path / "valid.jsonl"
    valid_file.write_text('{"a": 1}\n', encoding="utf-8")
    malformed_file = tmp_path / "malformed.jsonl"
    malformed_file.write_text('{"a": 1}\nnot valid json\n', encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        with pytest.raises(duckdb.InvalidInputException):
            tasks.jsonl_to_parquet.run(
                input_files=[
                    {"path": str(valid_file), "display_name": "valid.jsonl"},
                    {"path": str(malformed_file), "display_name": "malformed.jsonl"},
                ],
                output_path=str(output_dir),
                workflow_id="wf-multi-fail",
            )

    assert list(output_dir.iterdir()) == []


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_cleanup_on_write_failure(mock_telemetry, tmp_path):
    """If an error happens after the output file exists, the partial file is deleted."""
    input_file = tmp_path / "sample.jsonl"
    input_file.write_text('{"a": 1}\n', encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    def _fail_after_creating(input_path, output_path, **kwargs):
        with open(output_path, "wb") as fh:
            fh.write(b"partial")
        raise RuntimeError("simulated write failure")

    with mock.patch("src.tasks._convert_jsonl_to_parquet", side_effect=_fail_after_creating):
        with pytest.raises(RuntimeError, match="simulated write failure"):
            tasks.jsonl_to_parquet.run(
                input_files=[{"path": str(input_file), "display_name": "sample.jsonl"}],
                output_path=str(output_dir),
                workflow_id="wf-cleanup",
            )

    assert list(output_dir.iterdir()) == []


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_ignore_errors(mock_telemetry, tmp_path):
    """Malformed JSON lines are skipped when ignore_errors is enabled."""
    input_file = tmp_path / "malformed.jsonl"
    input_file.write_text('{"a": 1}\nnot valid json\n{"a": 2}\n', encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "malformed.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-ignore",
            task_config={"ignore_errors": True},
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        values = [
            row[0]
            for row in conn.read_parquet(out_path).fetchall()
            if row[0] is not None
        ]
        assert values == [1, 2]


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_empty_file(mock_telemetry, tmp_path):
    """Empty JSONL file converts cleanly to an empty Parquet file."""
    input_file = tmp_path / "empty.jsonl"
    input_file.write_text("", encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "empty.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-empty",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        assert conn.read_parquet(out_path).fetchall() == []


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_filtering_multiple_and_missing_path(mock_telemetry, tmp_path):
    """Filter compatible inputs by filename/data_type/mime_type and skip entries without path."""
    f_jsonl = tmp_path / "a.jsonl"
    f_jsonl.write_text('{"x": 1}\n', encoding="utf-8")
    f_ndjson = tmp_path / "b.ndjson"
    f_ndjson.write_text('{"x": 2}\n', encoding="utf-8")
    f_by_dtype = tmp_path / "c.raw"
    f_by_dtype.write_text('{"x": 3}\n', encoding="utf-8")
    f_by_mime = tmp_path / "d.raw"
    f_by_mime.write_text('{"x": 4}\n', encoding="utf-8")
    f_txt = tmp_path / "notes.txt"
    f_txt.write_text("not jsonl\n", encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    inputs = [
        {"display_name": "missing_path_first.jsonl"},
        {"path": str(f_jsonl), "display_name": "a.jsonl"},
        {"path": str(f_ndjson), "display_name": "b.ndjson"},
        {"path": str(f_by_dtype), "display_name": "c.raw", "data_type": "cloud-logs:gcp:jsonl"},
        {"path": str(f_by_mime), "display_name": "d.raw", "mime_type": "application/x-ndjson"},
        {"path": str(f_txt), "display_name": "notes.txt", "mime_type": "text/plain"},
        {"display_name": "missing_path_last.jsonl"},
    ]

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event") as mock_send_event:
        encoded = tasks.jsonl_to_parquet.run(
            input_files=inputs,
            output_path=str(output_dir),
            workflow_id="wf-multi",
        )

    result = _decode_task_result(encoded)
    names = [f["display_name"] for f in result["output_files"]]
    assert names == ["a.parquet", "b.parquet", "c.raw.parquet", "d.raw.parquet"]
    assert result["meta"]["converted_files"] == 4
    assert mock_send_event.call_args_list == [
        mock.call("task-progress", data={"processed_files": i, "total_files": 4})
        for i in range(1, 5)
    ]


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_no_compatible_inputs(mock_telemetry, tmp_path):
    """Return empty output list with warning when no compatible JSONL files exist."""
    encoded = tasks.jsonl_to_parquet.run(
        input_files=[{"path": "/tmp/notes.txt", "display_name": "notes.txt"}],
        output_path=str(tmp_path),
        workflow_id="wf-none",
    )

    result = _decode_task_result(encoded)
    assert result["output_files"] == []
    assert "No compatible JSONL input files" in result["meta"]["warnings"]


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_pipe_result(mock_telemetry, tmp_path):
    """Read compatible files piped from an upstream task result."""
    input_file = tmp_path / "piped.json_line"
    input_file.write_text('{"stage": "upstream"}\n', encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    upstream_result = create_task_result(
        output_files=[
            {
                "path": str(input_file),
                "display_name": "artifact.plaso.json_line",
                "data_type": "plaso:psort:json_line",
            }
        ],
        workflow_id="wf-pipe",
    )

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            pipe_result=upstream_result,
            output_path=str(output_dir),
            workflow_id="wf-pipe",
        )

    out_meta = _decode_task_result(encoded)["output_files"][0]
    assert out_meta["display_name"] == "artifact.plaso.parquet"
    with duckdb.connect() as conn:
        assert conn.read_parquet(out_meta["path"]).fetchall() == [("upstream",)]


def test_on_task_prerun():
    """Verify task_prerun signal binds logging metadata."""
    mock_task = mock.Mock()
    mock_task.name = tasks.TASK_NAME

    with mock.patch.object(tasks.log_root, "bind") as mock_bind:
        tasks.on_task_prerun(
            sender=None,
            task_id="task-123",
            task=mock_task,
            args=(),
            kwargs={},
        )

    mock_bind.assert_called_once_with(
        task_id="task-123",
        task_name=tasks.TASK_NAME,
        worker_name=tasks.TASK_METADATA["display_name"],
    )


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_mixed_sign_integers_stay_int64(mock_telemetry, tmp_path):
    """Mixed positive/negative 64-bit integers write as INT64, not lossy Float64."""
    input_file = tmp_path / "plaso.json_line"
    input_file.write_text(
        '{"timestamp": 1700000000000001, "message": "modern", "date_time": {"timestamp": 1700000000000001, "type": "a"}}\n'
        '{"timestamp": -11644473600000001, "message": "filetime", "date_time": {"timestamp": -11644473600000001, "type": "b"}}\n'
        '{"timestamp": 0, "message": "epoch", "date_time": null}\n',
        encoding="utf-8",
    )
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "plaso.json_line"}],
            output_path=str(output_dir),
            workflow_id="wf-int64",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        rel = conn.read_parquet(out_path)
        col_types = dict(zip(rel.columns, [str(t) for t in rel.types]))
        assert col_types["timestamp"] == "BIGINT"
        assert col_types["message"] == "VARCHAR"
        assert col_types["date_time"] == 'STRUCT("timestamp" BIGINT, "type" VARCHAR)'
        rows = conn.execute(
            "SELECT timestamp, message, date_time FROM read_parquet(?) ORDER BY timestamp",
            [out_path],
        ).fetchall()
        assert rows == [
            (-11644473600000001, "filetime", {"timestamp": -11644473600000001, "type": "b"}),
            (0, "epoch", None),
            (1700000000000001, "modern", {"timestamp": 1700000000000001, "type": "a"}),
        ]


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_uint64_integers_stay_ubigint(mock_telemetry, tmp_path):
    """Unsigned 64-bit integers above INT64_MAX write as UBIGINT, not Float64."""
    input_file = tmp_path / "uint64.jsonl"
    input_file.write_text(
        '{"id": 18446744073709551615}\n'
        '{"id": 1}\n',
        encoding="utf-8",
    )
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "uint64.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-uint64",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        rel = conn.read_parquet(out_path)
        assert [str(t) for t in rel.types] == ["UBIGINT"]
        rows = conn.execute("SELECT id FROM read_parquet(?) ORDER BY id", [out_path]).fetchall()
        assert rows == [(1,), (18446744073709551615,)]


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_over_64bit_integers_avoid_float(mock_telemetry, tmp_path):
    """Integers spanning negative and >INT64_MAX write as exact DECIMAL(38,0)."""
    input_file = tmp_path / "huge.jsonl"
    input_file.write_text(
        '{"val": 9223372036854775808}\n'
        '{"val": -1}\n',
        encoding="utf-8",
    )
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "huge.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-huge",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        rel = conn.read_parquet(out_path)
        assert [str(t) for t in rel.types] == ["DECIMAL(38,0)"]
        rows = conn.execute("SELECT val FROM read_parquet(?) ORDER BY val", [out_path]).fetchall()
        assert rows == [(Decimal("-1"),), (Decimal("9223372036854775808"),)]


def test_narrow_hugeint_type_all_null():
    """All-null HUGEINT bounds narrow to BIGINT."""
    assert tasks._narrow_hugeint_type(None, None) == "BIGINT"


def test_convert_jsonl_to_parquet_invalid_compression(tmp_path):
    """_convert_jsonl_to_parquet rejects unsupported compression codecs directly."""
    with pytest.raises(ValueError, match="Unsupported Parquet compression 'lzma'"):
        tasks._convert_jsonl_to_parquet(
            str(tmp_path / "in.jsonl"),
            str(tmp_path / "out.parquet"),
            compression="lzma",
        )


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_empty_json_key_in_struct_does_not_crash(
    mock_telemetry, tmp_path
):
    """Empty-string JSON keys in structs skip narrowing instead of failing SQL binding."""
    input_file = tmp_path / "empty_key.jsonl"
    input_file.write_text(
        '{"timestamp": 1700000000000001, "reg": {"": "default", "ts": 10}, "nested": {"inner": {"": "a"}, "ts": 10}, "with_list": {"items": [{"": "x"}], "ts": 10}}\n'
        '{"timestamp": -11644473600000001, "reg": {"": "default2", "ts": -10}, "nested": {"inner": {"": "b"}, "ts": -10}, "with_list": {"items": [{"": "y"}], "ts": -10}}\n',
        encoding="utf-8",
    )
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "empty_key.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-empty-key",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        rel = conn.read_parquet(out_path)
        col_types = dict(zip(rel.columns, [str(t) for t in rel.types]))
        assert col_types["timestamp"] == "BIGINT"
        rows = conn.execute(
            "SELECT timestamp FROM read_parquet(?) ORDER BY timestamp",
            [out_path],
        ).fetchall()
        assert rows == [(-11644473600000001,), (1700000000000001,)]


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_src_struct_does_not_collide_with_sql_alias(
    mock_telemetry, tmp_path
):
    """A struct column named _src with a field matching a top-level column narrows cleanly."""
    input_file = tmp_path / "alias_collision.jsonl"
    input_file.write_text(
        '{"ts": "not-an-int", "_src": {"ts": 1700000000000001}}\n'
        '{"ts": "still-a-str", "_src": {"ts": -11644473600000001}}\n',
        encoding="utf-8",
    )
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "alias_collision.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-alias",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        rel = conn.read_parquet(out_path)
        col_types = dict(zip(rel.columns, [str(t) for t in rel.types]))
        assert col_types["ts"] == "VARCHAR"
        assert col_types["_src"] == "STRUCT(ts BIGINT)"
        rows = conn.execute(
            'SELECT ts, "_src" FROM read_parquet(?) ORDER BY ts',
            [out_path],
        ).fetchall()
        assert rows == [
            ("not-an-int", {"ts": 1700000000000001}),
            ("still-a-str", {"ts": -11644473600000001}),
        ]


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_sparse_jsonl_preserves_top_level_columns(
    mock_telemetry, tmp_path
):
    """Sparse JSONL below field_appearance_threshold stays columnar instead of MAP."""
    input_file = tmp_path / "sparse.jsonl"
    lines = [
        json.dumps(
            {
                "timestamp": 1700000000000000 + i,
                "message": f"event {i}",
                "data_type": f"parser:type_{i}",
                f"attr_{i}": f"val_{i}",
            }
        )
        for i in range(40)
    ]
    input_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "sparse.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-sparse",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        rel = conn.read_parquet(out_path)
        col_types = dict(zip(rel.columns, [str(t) for t in rel.types]))
        assert "json" not in col_types
        assert col_types["timestamp"] == "BIGINT"
        assert col_types["message"] == "VARCHAR"
        assert col_types["data_type"] == "VARCHAR"
        assert col_types["attr_0"] == "VARCHAR"
        assert col_types["attr_39"] == "VARCHAR"
        rows = conn.execute(
            "SELECT timestamp, message, data_type, attr_0, attr_39 "
            "FROM read_parquet(?) ORDER BY timestamp",
            [out_path],
        ).fetchall()
        assert len(rows) == 40
        assert rows[0] == (1700000000000000, "event 0", "parser:type_0", "val_0", None)
        assert rows[-1] == (
            1700000000000039,
            "event 39",
            "parser:type_39",
            None,
            "val_39",
        )


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_wide_jsonl_over_200_keys_preserves_top_level_columns(
    mock_telemetry, tmp_path
):
    """Wide uniform-type JSONL exceeding 200 keys stays columnar instead of MAP."""
    input_file = tmp_path / "wide.jsonl"
    row = {
        "timestamp": "2024-11-14T10:15:02Z",
        "message": "wide event",
        "data_type": "plaso:wide",
        **{f"field_{i}": f"v{i}" for i in range(210)},
    }
    input_file.write_text(json.dumps(row) + "\n", encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "wide.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-wide",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        rel = conn.read_parquet(out_path)
        col_types = dict(zip(rel.columns, [str(t) for t in rel.types]))
        assert "json" not in col_types
        assert len(col_types) == 213
        assert col_types["message"] == "VARCHAR"
        assert col_types["data_type"] == "VARCHAR"
        assert col_types["field_0"] == "VARCHAR"
        assert col_types["field_209"] == "VARCHAR"
        result = conn.execute(
            "SELECT message, data_type, field_0, field_209 FROM read_parquet(?)",
            [out_path],
        ).fetchone()
        assert result == ("wide event", "plaso:wide", "v0", "v209")


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_nested_sparse_dict_stays_map_with_case_colliding_keys(
    mock_telemetry, tmp_path
):
    """Normal top-level JSONL keeps sparse nested dicts as MAP, preserving key case."""
    input_file = tmp_path / "nested_map.jsonl"
    lines = [
        json.dumps(
            {
                "timestamp": 1700000000000000,
                "message": "req 0",
                "headers": {"Host": "example.com", "X-Req-0": "0"},
            }
        ),
        json.dumps(
            {
                "timestamp": 1700000000000001,
                "message": "req 1",
                "headers": {"host": "other.example", "X-Req-1": "1"},
            }
        ),
        *[
            json.dumps(
                {
                    "timestamp": 1700000000000000 + i,
                    "message": f"req {i}",
                    "headers": {f"X-Custom-{i}": str(i)},
                }
            )
            for i in range(2, 40)
        ],
    ]
    input_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "nested_map.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-nested-map",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        rel = conn.read_parquet(out_path)
        col_types = dict(zip(rel.columns, [str(t) for t in rel.types]))
        assert col_types["timestamp"] == "BIGINT"
        assert col_types["message"] == "VARCHAR"
        assert col_types["headers"] == "MAP(VARCHAR, VARCHAR)"
        rows = conn.execute(
            "SELECT timestamp, headers FROM read_parquet(?) "
            "WHERE timestamp IN (1700000000000000, 1700000000000001) "
            "ORDER BY timestamp",
            [out_path],
        ).fetchall()
        assert rows == [
            (1700000000000000, {"Host": "example.com", "X-Req-0": "0"}),
            (1700000000000001, {"host": "other.example", "X-Req-1": "1"}),
        ]


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_late_sparse_collapse_past_default_sample(
    mock_telemetry, tmp_path
):
    """Files that stay columnar in the first 20,480 rows but collapse later still expand."""
    input_file = tmp_path / "late_collapse.jsonl"
    dense_line = '{"timestamp": 1700000000000000, "message": "ok"}\n'
    sparse_tail = "".join(
        json.dumps(
            {
                "timestamp": 1700000000000001 + i,
                "message": f"late {i}",
                f"late_attr_{i}": f"v{i}",
            }
        )
        + "\n"
        for i in range(40)
    )
    input_file.write_text(dense_line * 20500 + sparse_tail, encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[
                {"path": str(input_file), "display_name": "late_collapse.jsonl"}
            ],
            output_path=str(output_dir),
            workflow_id="wf-late-collapse",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        rel = conn.read_parquet(out_path)
        col_types = dict(zip(rel.columns, [str(t) for t in rel.types]))
        assert "json" not in col_types
        assert col_types["timestamp"] == "BIGINT"
        assert col_types["message"] == "VARCHAR"
        assert col_types["late_attr_0"] == "VARCHAR"
        assert col_types["late_attr_39"] == "VARCHAR"
        count = conn.execute("SELECT count(*) FROM read_parquet(?)", [out_path]).fetchone()[0]
        assert count == 20540


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_mixed_type_and_all_null_json_columns_write_as_varchar(
    mock_telemetry, tmp_path
):
    """Mixed-type and all-null columns write as Parquet UTF8, not JsonType()."""
    input_file = tmp_path / "mixed_json.jsonl"
    rows = [
        {
            "id": 1,
            "file_reference": "63999-1",
            "entries": ["a", "b"],
            "all_null": None,
        },
        {
            "id": 2,
            "file_reference": 844424930157310,
            "entries": 'C:\\Users\\"alice"',
            "all_null": None,
        },
        {
            "id": 3,
            "file_reference": "",
            "entries": True,
            "all_null": None,
        },
        {
            "id": 4,
            "file_reference": None,
            "entries": {"k": "v"},
            "all_null": None,
        },
    ]
    input_file.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "mixed_json.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-mixed-json",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        schema = conn.execute(
            "SELECT name, logical_type, converted_type FROM parquet_schema(?)",
            [out_path],
        ).fetchall()
        assert all(
            logical != "JsonType()" and converted != "JSON"
            for _, logical, converted in schema
        )
        rel = conn.read_parquet(out_path)
        col_types = dict(zip(rel.columns, [str(t) for t in rel.types]))
        assert col_types == {
            "id": "BIGINT",
            "file_reference": "VARCHAR",
            "entries": "VARCHAR",
            "all_null": "VARCHAR",
        }
        result = conn.execute(
            "SELECT id, file_reference, entries, all_null "
            "FROM read_parquet(?) ORDER BY id",
            [out_path],
        ).fetchall()
        assert result == [
            (1, "63999-1", '["a","b"]', None),
            (2, "844424930157310", 'C:\\Users\\"alice"', None),
            (3, "", "true", None),
            (4, None, '{"k":"v"}', None),
        ]


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_nested_json_in_list_struct_and_map_writes_as_varchar(
    mock_telemetry, tmp_path
):
    """Nested JSON leaves in lists, structs (with HUGEINT), and maps write as VARCHAR."""
    input_file = tmp_path / "nested_json.jsonl"
    lines = [
        json.dumps(
            {
                "id": 1,
                "settings": [["1200", 3]],
                "meta": {"ts": 1700000000000001, "ver": "6.3"},
                "props": {"k_int": 1, "k_0": "a"},
            }
        ),
        json.dumps(
            {
                "id": 2,
                "settings": [["1400", "enabled"]],
                "meta": {"ts": -11644473600000001, "ver": 30},
                "props": {"k_str": "two", "k_1": "b"},
            }
        ),
        *[
            json.dumps(
                {
                    "id": i,
                    "settings": None,
                    "meta": None,
                    "props": {f"k_{i}": i},
                }
            )
            for i in range(3, 42)
        ],
    ]
    input_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "nested_json.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-nested-json",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        schema = conn.execute(
            "SELECT name, logical_type, converted_type FROM parquet_schema(?)",
            [out_path],
        ).fetchall()
        assert all(
            logical != "JsonType()" and converted != "JSON"
            for _, logical, converted in schema
        )
        rel = conn.read_parquet(out_path)
        col_types = dict(zip(rel.columns, [str(t) for t in rel.types]))
        assert col_types["settings"] == "VARCHAR[][]"
        assert col_types["meta"] == "STRUCT(ts BIGINT, ver VARCHAR)"
        assert col_types["props"] == "MAP(VARCHAR, VARCHAR)"
        rows = conn.execute(
            "SELECT id, settings, meta, props FROM read_parquet(?) "
            "WHERE id IN (1, 2) ORDER BY id",
            [out_path],
        ).fetchall()
        assert rows == [
            (
                1,
                [['"1200"', "3"]],
                {"ts": 1700000000000001, "ver": '"6.3"'},
                {"k_int": "1", "k_0": '"a"'},
            ),
            (
                2,
                [['"1400"', '"enabled"']],
                {"ts": -11644473600000001, "ver": "30"},
                {"k_str": '"two"', "k_1": '"b"'},
            ),
        ]


@mock.patch("src.tasks.telemetry")
def test_jsonl_to_parquet_unnamed_struct_with_json_leaf_writes_as_varchar(
    mock_telemetry, tmp_path
):
    """Unnamed structs containing JSON leaves serialize to UTF8 JSON strings."""
    input_file = tmp_path / "unnamed_json.jsonl"
    rows = [
        {"id": 1, "reg": {"": "default", "val": 1}, "items": [{"": 10}]},
        {"id": 2, "reg": {"": "default2", "val": "abc"}, "items": [{"": "ten"}]},
        {"id": 3, "reg": None, "items": None},
    ]
    input_file.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    with mock.patch.object(tasks.jsonl_to_parquet, "send_event"):
        encoded = tasks.jsonl_to_parquet.run(
            input_files=[{"path": str(input_file), "display_name": "unnamed_json.jsonl"}],
            output_path=str(output_dir),
            workflow_id="wf-unnamed-json",
        )

    out_path = _decode_task_result(encoded)["output_files"][0]["path"]
    with duckdb.connect() as conn:
        schema = conn.execute(
            "SELECT name, logical_type, converted_type FROM parquet_schema(?)",
            [out_path],
        ).fetchall()
        assert all(
            logical != "JsonType()" and converted != "JSON"
            for _, logical, converted in schema
        )
        rel = conn.read_parquet(out_path)
        col_types = dict(zip(rel.columns, [str(t) for t in rel.types]))
        assert col_types == {"id": "BIGINT", "reg": "VARCHAR", "items": "VARCHAR"}
        result = conn.execute(
            "SELECT id, reg, items FROM read_parquet(?) ORDER BY id",
            [out_path],
        ).fetchall()
        assert result == [
            (1, '{"":"default","val":1}', '[{"":10}]'),
            (2, '{"":"default2","val":"abc"}', '[{"":"ten"}]'),
            (3, None, None),
        ]
