# Copyright 2024 Google LLC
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
import pytest
from unittest.mock import MagicMock, Mock, patch

from src import extractfiles


@pytest.fixture
def mock_dependencies():
    """Mocks dependencies for extract_full_file_path_task."""
    with (
        patch("src.extractfiles.get_input_files") as mock_get_input_files,
        patch("src.extractfiles.create_output_file") as mock_create_output_file,
        patch("src.extractfiles.create_task_result") as mock_create_task_result,
        patch("src.extractfiles.BlockDevice") as mock_block_device,
        patch("src.extractfiles.shutil.copy") as mock_shutil_copy,
        patch("src.extractfiles.os.path.exists") as mock_exists,
        patch("src.extractfiles.os.path.isfile") as mock_isfile,
        patch("src.extractfiles.telemetry") as mock_telemetry,
    ):
        yield {
            "get_input_files": mock_get_input_files,
            "create_output_file": mock_create_output_file,
            "create_task_result": mock_create_task_result,
            "block_device": mock_block_device,
            "shutil_copy": mock_shutil_copy,
            "exists": mock_exists,
            "isfile": mock_isfile,
            "telemetry": mock_telemetry,
        }


@pytest.fixture
def mock_celery_task():
    """Mock the Celery task instance (self)."""
    task = MagicMock()
    task.send_event = MagicMock()
    return task


def test_extract_full_file_path_task_success(mock_celery_task, mock_dependencies):
    """Test successful extraction of files."""
    mock_dependencies["get_input_files"].return_value = [
        {"id": "file1", "path": "/path/to/image.raw"}
    ]

    mock_bd_instance = mock_dependencies["block_device"].return_value
    mock_bd_instance.mount.return_value = ["/mnt/partition1"]

    mock_dependencies["exists"].return_value = True
    mock_dependencies["isfile"].return_value = True

    mock_output_file = Mock()
    mock_output_file.path = "/tmp/output/extracted_file"
    mock_output_file.to_dict.return_value = {"id": "out1", "display_name": "file.txt"}
    mock_dependencies["create_output_file"].return_value = mock_output_file

    mock_dependencies["create_task_result"].return_value = "serialized_result"

    result = extractfiles.extract_full_file_path_task.__class__.run(
        mock_celery_task,
        pipe_result=None,
        input_files=[{"id": "file1"}],
        output_path="/tmp/output",
        workflow_id="wf1",
        task_config={"file_paths": "/Windows/System32/config/SYSTEM\n/etc/passwd"},
    )

    assert result == "serialized_result"
    mock_dependencies["get_input_files"].assert_called_once()
    mock_bd_instance.setup.assert_called_once()
    mock_bd_instance.mount.assert_called_once()
    mock_bd_instance.umount.assert_called_once()

    # Check if create_output_file was called for each found file
    # In this test, we mocked exists/isfile to return True for everything
    # file_paths has 2 lines, so it should be called at least once per path per mountpoint
    assert mock_dependencies["create_output_file"].call_count == 2
    assert mock_dependencies["shutil_copy"].call_count == 2
    mock_celery_task.send_event.assert_called_with("task-progress")
    assert mock_dependencies["create_task_result"].call_args.kwargs["task_report"] is None


def test_extract_full_file_path_task_no_file_paths(mock_celery_task, mock_dependencies):
    """Test task with no file paths provided."""
    mock_dependencies["get_input_files"].return_value = [
        {"id": "file1", "path": "/path/to/image.raw"}
    ]
    mock_dependencies["create_task_result"].return_value = "empty_result"

    result = extractfiles.extract_full_file_path_task.__class__.run(
        mock_celery_task, task_config={"file_paths": ""}, workflow_id="wf1"
    )

    assert result == "empty_result"
    mock_dependencies["create_task_result"].assert_called_once_with(
        output_files=[],
        workflow_id="wf1",
    )
    mock_dependencies["block_device"].assert_not_called()


def test_extract_full_file_path_task_no_input_files(
    mock_celery_task, mock_dependencies
):
    """Test task with no input files."""
    mock_dependencies["get_input_files"].return_value = []
    mock_dependencies["create_task_result"].return_value = "empty_result"

    result = extractfiles.extract_full_file_path_task.__class__.run(
        mock_celery_task,
        input_files=[],
        task_config={"file_paths": "/some/path"},
        workflow_id="wf1",
    )

    assert result == "empty_result"
    # Should still call create_task_result at the end
    assert mock_dependencies["create_task_result"].call_count == 1


def test_extract_full_file_path_task_mount_failure(mock_celery_task, mock_dependencies):
    """Test task when mount returns no mountpoints."""
    mock_dependencies["get_input_files"].return_value = [
        {"id": "file1", "path": "/path/to/image.raw"}
    ]

    mock_bd_instance = mock_dependencies["block_device"].return_value
    mock_bd_instance.mount.return_value = []

    mock_dependencies["create_task_result"].return_value = "result"

    result = extractfiles.extract_full_file_path_task.__class__.run(
        mock_celery_task, task_config={"file_paths": "/path/to/file"}, workflow_id="wf1"
    )

    assert result == "result"
    mock_bd_instance.mount.assert_called_once()
    mock_dependencies["create_output_file"].assert_not_called()
    mock_bd_instance.umount.assert_called_once()
    task_report = mock_dependencies["create_task_result"].call_args.kwargs["task_report"]
    assert task_report["summary"] == "1 file(s) could not be extracted."
    assert "/path/to/file" in task_report["content"]
    assert "no mountpoints found" in task_report["content"]


def test_extract_full_file_path_task_file_not_found(
    mock_celery_task, mock_dependencies
):
    """Test task when requested files are not found."""
    mock_dependencies["get_input_files"].return_value = [
        {"id": "file1", "path": "/path/to/image.raw"}
    ]

    mock_bd_instance = mock_dependencies["block_device"].return_value
    mock_bd_instance.mount.return_value = ["/mnt/partition1"]

    mock_dependencies["exists"].return_value = False

    mock_dependencies["create_task_result"].return_value = "result"

    result = extractfiles.extract_full_file_path_task.__class__.run(
        mock_celery_task, task_config={"file_paths": "/path/to/file"}, workflow_id="wf1"
    )

    assert result == "result"
    mock_dependencies["create_output_file"].assert_not_called()
    mock_bd_instance.umount.assert_called_once()
    task_report = mock_dependencies["create_task_result"].call_args.kwargs["task_report"]
    assert task_report["summary"] == "1 file(s) could not be extracted."
    assert "/path/to/file" in task_report["content"]
    assert "not found" in task_report["content"]


def test_extract_full_file_path_task_copy_failure(mock_celery_task, mock_dependencies):
    """A copy failure is recorded in task_report instead of failing the task."""
    mock_dependencies["get_input_files"].return_value = [
        {"id": "file1", "path": "/path/to/image.raw"}
    ]

    mock_bd_instance = mock_dependencies["block_device"].return_value
    mock_bd_instance.mount.return_value = ["/mnt/partition1"]

    mock_dependencies["exists"].return_value = True
    mock_dependencies["isfile"].return_value = True

    mock_output_file = Mock()
    mock_dependencies["create_output_file"].return_value = mock_output_file

    mock_dependencies["shutil_copy"].side_effect = Exception("Copy failed")

    mock_dependencies["create_task_result"].return_value = "result"

    result = extractfiles.extract_full_file_path_task.__class__.run(
        mock_celery_task,
        task_config={"file_paths": "/path/to/file"},
        workflow_id="wf1",
    )

    assert result == "result"
    mock_dependencies["shutil_copy"].assert_called_once()
    mock_bd_instance.umount.assert_called_once()
    task_report = mock_dependencies["create_task_result"].call_args.kwargs["task_report"]
    assert task_report["summary"] == "1 file(s) could not be extracted."
    assert "/path/to/file" in task_report["content"]
    assert "copy failed" in task_report["content"]


def test_extract_full_file_path_task_copy_failure_partial_success(
    mock_celery_task, mock_dependencies
):
    """A failed copy does not fail the task when another file was extracted."""
    mock_dependencies["get_input_files"].return_value = [
        {"id": "file1", "path": "/path/to/image.raw"}
    ]

    mock_bd_instance = mock_dependencies["block_device"].return_value
    mock_bd_instance.mount.return_value = ["/mnt/partition1"]

    mock_dependencies["exists"].return_value = True
    mock_dependencies["isfile"].return_value = True

    mock_output_file = Mock()
    mock_output_file.path = "/tmp/output/extracted_file"
    mock_output_file.to_dict.return_value = {"id": "out1", "display_name": "file.txt"}
    mock_dependencies["create_output_file"].return_value = mock_output_file

    mock_dependencies["shutil_copy"].side_effect = [Exception("Copy failed"), None]
    mock_dependencies["create_task_result"].return_value = "result"

    result = extractfiles.extract_full_file_path_task.__class__.run(
        mock_celery_task,
        task_config={"file_paths": "/first\n/second"},
        workflow_id="wf1",
    )

    assert result == "result"
    assert mock_dependencies["shutil_copy"].call_count == 2
    mock_dependencies["create_task_result"].assert_called_once()
    assert (
        len(mock_dependencies["create_task_result"].call_args.kwargs["output_files"])
        == 1
    )
    task_report = mock_dependencies["create_task_result"].call_args.kwargs["task_report"]
    assert task_report["summary"] == "1 file(s) could not be extracted."
    assert "/first" in task_report["content"]
    assert "copy failed" in task_report["content"]
    mock_bd_instance.umount.assert_called_once()


def test_extract_full_file_path_task_setup_exception(
    mock_celery_task, mock_dependencies
):
    """A setup failure must fail the task, not return success."""
    mock_dependencies["get_input_files"].return_value = [
        {"id": "file1", "path": "/path/to/image.raw"}
    ]

    mock_bd_instance = mock_dependencies["block_device"].return_value
    mock_bd_instance.setup.side_effect = Exception("Setup failed")

    with pytest.raises(Exception, match="Setup failed"):
        extractfiles.extract_full_file_path_task.__class__.run(
            mock_celery_task,
            task_config={"file_paths": "/path/to/file"},
            workflow_id="wf1",
        )

    mock_bd_instance.setup.assert_called_once()
    mock_bd_instance.umount.assert_called_once()


def test_extract_full_file_path_task_mount_exception(
    mock_celery_task, mock_dependencies
):
    """A mount failure must fail the task, not return success."""
    mock_dependencies["get_input_files"].return_value = [
        {"id": "file1", "path": "/path/to/image.raw"}
    ]

    mock_bd_instance = mock_dependencies["block_device"].return_value
    mock_bd_instance.mount.side_effect = Exception("Mount failed")

    with pytest.raises(Exception, match="Mount failed"):
        extractfiles.extract_full_file_path_task.__class__.run(
            mock_celery_task,
            task_config={"file_paths": "/path/to/file"},
            workflow_id="wf1",
        )

    mock_bd_instance.mount.assert_called_once()
    mock_bd_instance.umount.assert_called_once()


def test_extract_full_file_path_task_path_traversal_raises(
    mock_celery_task, mock_dependencies
):
    """A path traversal attempt must fail the task and still unmount the image."""
    mock_dependencies["get_input_files"].return_value = [
        {"id": "file1", "path": "/path/to/image.raw"}
    ]

    mock_bd_instance = mock_dependencies["block_device"].return_value
    mock_bd_instance.mount.return_value = ["/mnt/partition1"]

    with pytest.raises(RuntimeError, match="Path traversal attempt detected"):
        extractfiles.extract_full_file_path_task.__class__.run(
            mock_celery_task,
            task_config={"file_paths": "../../etc/passwd"},
            workflow_id="wf1",
        )

    mock_bd_instance.umount.assert_called_once()
    mock_dependencies["create_output_file"].assert_not_called()


def test_extract_full_file_path_task_multi_mountpoint_second_partition(
    tmp_path, mock_celery_task
):
    """A file missing on the first partition but present on the second succeeds with no task_report."""
    part1 = tmp_path / "part1"
    part1.mkdir()
    part2 = tmp_path / "part2"
    (part2 / "etc").mkdir(parents=True)
    target_file = part2 / "etc" / "hosts"
    target_file.write_text("127.0.0.1 localhost")

    output_dir = tmp_path / "output"
    output_dir.mkdir()

    captured = {}

    def fake_create_task_result(**kwargs):
        captured.update(kwargs)
        return "serialized_result"

    mock_bd = MagicMock()
    mock_bd.mount.return_value = [str(part1), str(part2)]

    with (
        patch(
            "src.extractfiles.get_input_files",
            return_value=[{"id": 1, "path": "/path/to/image.raw"}],
        ),
        patch("src.extractfiles.BlockDevice", return_value=mock_bd),
        patch(
            "src.extractfiles.create_task_result", side_effect=fake_create_task_result
        ),
        patch("src.extractfiles.telemetry"),
    ):
        result = extractfiles.extract_full_file_path_task.__class__.run(
            mock_celery_task,
            output_path=str(output_dir),
            workflow_id="wf-multi-part",
            task_config={"file_paths": "/etc/hosts"},
        )

    assert result == "serialized_result"
    mock_bd.umount.assert_called_once()
    assert len(captured["output_files"]) == 1
    assert captured["output_files"][0]["display_name"] == "hosts"
    assert captured["task_report"] is None


def test_extract_full_file_path_task_multiple_images_reports_failing_image(
    tmp_path, mock_celery_task
):
    """When one of multiple disk images misses a path, task_report identifies the failing image."""
    mnt1 = tmp_path / "mnt1"
    (mnt1 / "etc" / "nginx").mkdir(parents=True)
    (mnt1 / "etc" / "nginx" / "nginx.conf").write_text("worker_processes 1;")

    mnt2 = tmp_path / "mnt2"
    mnt2.mkdir()

    output_dir = tmp_path / "output"
    output_dir.mkdir()

    captured = {}

    def fake_create_task_result(**kwargs):
        captured.update(kwargs)
        return "serialized_result"

    mock_bd1 = MagicMock()
    mock_bd1.mount.return_value = [str(mnt1)]
    mock_bd2 = MagicMock()
    mock_bd2.mount.return_value = [str(mnt2)]

    with (
        patch(
            "src.extractfiles.get_input_files",
            return_value=[
                {
                    "id": 1,
                    "path": "/data/uuid-1.raw",
                    "display_name": "web-01.raw",
                },
                {
                    "id": 2,
                    "path": "/data/uuid-2.raw",
                    "display_name": "web-02.raw",
                },
            ],
        ),
        patch("src.extractfiles.BlockDevice", side_effect=[mock_bd1, mock_bd2]),
        patch(
            "src.extractfiles.create_task_result", side_effect=fake_create_task_result
        ),
        patch("src.extractfiles.telemetry"),
    ):
        result = extractfiles.extract_full_file_path_task.__class__.run(
            mock_celery_task,
            output_path=str(output_dir),
            workflow_id="wf-multi-img",
            task_config={"file_paths": "/etc/nginx/nginx.conf"},
        )

    assert result == "serialized_result"
    mock_bd1.umount.assert_called_once()
    mock_bd2.umount.assert_called_once()
    assert len(captured["output_files"]) == 1
    assert captured["output_files"][0]["display_name"] == "nginx.conf"
    task_report = captured["task_report"]
    assert task_report is not None
    assert task_report["summary"] == "1 file(s) could not be extracted."
    assert "web-02.raw" in task_report["content"]
    assert "web-01.raw" not in task_report["content"]
    assert "/etc/nginx/nginx.conf" in task_report["content"]
    assert "not found" in task_report["content"]


def test_extract_full_file_path_task_no_path_in_input(
    mock_celery_task, mock_dependencies
):
    """Test task when an input file has no path."""
    mock_dependencies["get_input_files"].return_value = [
        {"id": "file1"}  # No "path" key
    ]

    mock_dependencies["create_task_result"].return_value = "result"

    extractfiles.extract_full_file_path_task.__class__.run(
        mock_celery_task, task_config={"file_paths": "/path/to/file"}, workflow_id="wf1"
    )

    mock_dependencies["block_device"].assert_not_called()


def test_on_task_prerun():
    """Test on_task_prerun signal handler."""
    mock_task = Mock()
    mock_task.name = "test_task"
    with patch("src.extractfiles.log_root") as mock_log_root:
        extractfiles.on_task_prerun(
            sender=None, task_id="task_id", task=mock_task, args=None, kwargs=None
        )
        mock_log_root.bind.assert_called_once_with(
            task_id="task_id",
            task_name="test_task",
            worker_name=extractfiles.TASK_METADATA.get("task_config", {})[0].get(
                "name"
            ),
        )


def test_extract_full_file_path_task_skips_symlinks(tmp_path, mock_celery_task):
    """Direct symlinks inside a mounted disk image must not be copied into storage."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    secret_file = outside_dir / "secret.txt"
    secret_file.write_text("host secret")

    mountpoint = tmp_path / "mnt"
    mountpoint.mkdir()
    real_file = mountpoint / "real.txt"
    real_file.write_text("disk evidence")
    os.symlink("real.txt", mountpoint / "rel_link.txt")
    os.symlink(str(secret_file), mountpoint / "abs_link.txt")
    os.symlink("missing_target", mountpoint / "dangling_link.txt")

    output_dir = tmp_path / "output"
    output_dir.mkdir()

    captured = {}

    def fake_create_task_result(**kwargs):
        captured.update(kwargs)
        return "serialized_result"

    mock_bd = MagicMock()
    mock_bd.mount.return_value = [str(mountpoint)]

    with (
        patch(
            "src.extractfiles.get_input_files",
            return_value=[{"id": 1, "path": "/path/to/image.raw"}],
        ),
        patch("src.extractfiles.BlockDevice", return_value=mock_bd),
        patch(
            "src.extractfiles.create_task_result", side_effect=fake_create_task_result
        ),
        patch("src.extractfiles.telemetry"),
    ):
        result = extractfiles.extract_full_file_path_task.__class__.run(
            mock_celery_task,
            pipe_result=None,
            input_files=None,
            output_path=str(output_dir),
            workflow_id="wf-symlinks",
            task_config={
                "file_paths": "/real.txt\n/rel_link.txt\n/abs_link.txt\n/dangling_link.txt"
            },
        )

    assert result == "serialized_result"
    mock_bd.umount.assert_called_once()

    output_files = captured["output_files"]
    assert len(output_files) == 1
    assert output_files[0]["display_name"] == "real.txt"
    assert not os.path.islink(output_files[0]["path"])
    with open(output_files[0]["path"], encoding="utf-8") as fh:
        assert fh.read() == "disk evidence"
    assert not any(p.is_symlink() for p in output_dir.rglob("*"))

    task_report = captured["task_report"]
    assert task_report is not None
    assert task_report["summary"] == "3 file(s) could not be extracted."
    assert "image.raw" in task_report["content"]
    for skipped_path in ("/rel_link.txt", "/abs_link.txt", "/dangling_link.txt"):
        assert skipped_path in task_report["content"]
    assert "symlink skipped" in task_report["content"]


def test_extract_full_file_path_task_blocks_symlink_parent_traversal(
    tmp_path, mock_celery_task
):
    """A symlinked parent directory escaping the mountpoint is skipped without aborting remaining paths."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    secret_file = outside_dir / "secret.txt"
    secret_file.write_text("host secret")

    mountpoint = tmp_path / "mnt"
    mountpoint.mkdir()
    os.symlink(str(outside_dir), mountpoint / "escape")
    normal_file = mountpoint / "after.txt"
    normal_file.write_text("still extracted")

    output_dir = tmp_path / "output"
    output_dir.mkdir()

    captured = {}

    def fake_create_task_result(**kwargs):
        captured.update(kwargs)
        return "serialized_result"

    mock_bd = MagicMock()
    mock_bd.mount.return_value = [str(mountpoint)]

    with (
        patch(
            "src.extractfiles.get_input_files",
            return_value=[{"id": 1, "path": "/path/to/image.raw"}],
        ),
        patch("src.extractfiles.BlockDevice", return_value=mock_bd),
        patch(
            "src.extractfiles.create_task_result", side_effect=fake_create_task_result
        ),
        patch("src.extractfiles.telemetry"),
    ):
        extractfiles.extract_full_file_path_task.__class__.run(
            mock_celery_task,
            pipe_result=None,
            input_files=None,
            output_path=str(output_dir),
            workflow_id="wf-traversal",
            task_config={"file_paths": "/escape/secret.txt\n/after.txt"},
        )

    mock_bd.umount.assert_called_once()
    output_files = captured["output_files"]
    assert len(output_files) == 1
    assert output_files[0]["display_name"] == "after.txt"
    with open(output_files[0]["path"], encoding="utf-8") as fh:
        assert fh.read() == "still extracted"

    task_report = captured["task_report"]
    assert task_report is not None
    assert task_report["summary"] == "1 file(s) could not be extracted."
    assert "image.raw" in task_report["content"]
    assert "/escape/secret.txt" in task_report["content"]
    assert "resolves outside mountpoint" in task_report["content"]
