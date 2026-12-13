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

"""Tests for foreign-key and lookup indexes on SQLAlchemy models and Alembic migration."""

import io
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from datastores.sql.database import BaseModel

# Ensure all models are imported so BaseModel.metadata is fully populated.
import datastores.sql.models.file  # noqa: F401
import datastores.sql.models.folder  # noqa: F401
import datastores.sql.models.group  # noqa: F401
import datastores.sql.models.user  # noqa: F401
import datastores.sql.models.workflow  # noqa: F401

ALEMBIC_DIR = Path(__file__).resolve().parents[2] / "datastores" / "sql" / "alembic"
BASE_REVISION = "c8d4f2a91e05"

EXPECTED_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    # UserRole
    ("ix_userrole_user_id_folder_id", "userrole", ["user_id", "folder_id"]),
    ("ix_userrole_user_id_file_id", "userrole", ["user_id", "file_id"]),
    ("ix_userrole_folder_id", "userrole", ["folder_id"]),
    ("ix_userrole_file_id", "userrole", ["file_id"]),
    # GroupRole & group_user_association_table
    ("ix_grouprole_group_id_folder_id", "grouprole", ["group_id", "folder_id"]),
    ("ix_grouprole_group_id_file_id", "grouprole", ["group_id", "file_id"]),
    ("ix_grouprole_folder_id", "grouprole", ["folder_id"]),
    ("ix_grouprole_file_id", "grouprole", ["file_id"]),
    (
        "ix_group_user_association_table_user_id",
        "group_user_association_table",
        ["user_id"],
    ),
    # File, FileReport, FileSummary, FileChat, association tables
    ("ix_file_task_output_id", "file", ["task_output_id"]),
    ("ix_file_uuid", "file", ["uuid"]),
    ("ix_file_source_file_id", "file", ["source_file_id"]),
    ("ix_filereport_task_id", "filereport", ["task_id"]),
    ("ix_filereport_file_id", "filereport", ["file_id"]),
    ("ix_filereport_content_file_id", "filereport", ["content_file_id"]),
    ("ix_filesummary_file_id", "filesummary", ["file_id"]),
    ("ix_filechat_file_id", "filechat", ["file_id"]),
    (
        "ix_file_workflow_association_table_workflow_id",
        "file_workflow_association_table",
        ["workflow_id"],
    ),
    (
        "ix_file_task_input_association_file_id",
        "file_task_input_association",
        ["file_id"],
    ),
    # Workflow, Task, TaskReport
    ("ix_workflow_folder_id", "workflow", ["folder_id"]),
    ("ix_task_workflow_id", "task", ["workflow_id"]),
    ("ix_task_uuid", "task", ["uuid"]),
    ("ix_taskreport_task_id", "taskreport", ["task_id"]),
    # Folder
    ("ix_folder_user_id", "folder", ["user_id"]),
    ("ix_folder_parent_id", "folder", ["parent_id"]),
)

EXISTING_PARTIAL_INDEXES: tuple[tuple[str, str], ...] = (
    ("ix_file_folder_id_active", "file"),
    ("ix_folder_parent_id_active", "folder"),
    ("ix_folder_case_ref", "folder"),
    ("ix_task_workflow_id_non_terminal", "task"),
)


def _get_table_indexes(engine, table_name: str) -> dict[str, list[str]]:
    """Return {index_name: column_names} for all reflected indexes on a table."""
    inspector = inspect(engine)
    return {
        idx["name"]: list(idx["column_names"])
        for idx in inspector.get_indexes(table_name)
    }


def _make_alembic_config(
    sqlalchemy_url: str | None = None, output_buffer: io.StringIO | None = None
) -> Config:
    """Create a programmatic Alembic Config that leaves pytest logging untouched."""
    cfg = Config(output_buffer=output_buffer) if output_buffer is not None else Config()
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    if sqlalchemy_url is not None:
        cfg.set_main_option("sqlalchemy.url", sqlalchemy_url)
    return cfg


def test_model_metadata_declares_all_expected_indexes():
    """Fresh BaseModel.metadata.create_all creates all 25 indexes and keeps partials."""
    engine = create_engine("sqlite:///:memory:")
    try:
        BaseModel.metadata.create_all(engine)

        tables = {table for _, table, _ in EXPECTED_INDEXES} | {
            table for _, table in EXISTING_PARTIAL_INDEXES
        }
        indexes_by_table = {
            table: _get_table_indexes(engine, table) for table in tables
        }

        for index_name, table_name, expected_cols in EXPECTED_INDEXES:
            table_indexes = indexes_by_table[table_name]
            assert (
                index_name in table_indexes
            ), f"Missing index {index_name} on table {table_name}"
            assert table_indexes[index_name] == expected_cols

        for index_name, table_name in EXISTING_PARTIAL_INDEXES:
            assert (
                index_name in indexes_by_table[table_name]
            ), f"Missing existing partial index {index_name} on table {table_name}"
    finally:
        engine.dispose()


def test_alembic_has_single_head_chaining_from_base_revision():
    """Alembic has exactly one head revision whose down_revision is c8d4f2a91e05."""
    cfg = _make_alembic_config()
    script_dir = ScriptDirectory.from_config(cfg)
    heads = script_dir.get_heads()
    assert len(heads) == 1
    head_rev = script_dir.get_revision(heads[0])
    assert head_rev is not None
    assert head_rev.revision != BASE_REVISION
    assert head_rev.down_revision == BASE_REVISION


def test_alembic_sqlite_upgrade_downgrade_and_idempotency(tmp_path, monkeypatch):
    """Upgrade, downgrade, re-upgrade, and idempotent re-runs work cleanly on SQLite."""
    db_path = tmp_path / "migration_test.db"
    db_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("SQLALCHEMY_DATABASE_URL", db_url)

    engine = create_engine(db_url)
    try:
        # Build schema and strip only the 25 new indexes to match revision c8d4f2a91e05.
        BaseModel.metadata.create_all(engine)
        with engine.begin() as conn:
            for index_name, _, _ in EXPECTED_INDEXES:
                conn.execute(text(f"DROP INDEX IF EXISTS {index_name}"))

        cfg = _make_alembic_config(sqlalchemy_url=db_url)
        command.stamp(cfg, BASE_REVISION)

        # Pre-upgrade check: none of the 25 indexes exist, existing partials are intact.
        for index_name, table_name, _ in EXPECTED_INDEXES:
            assert index_name not in _get_table_indexes(engine, table_name)
        for index_name, table_name in EXISTING_PARTIAL_INDEXES:
            assert index_name in _get_table_indexes(engine, table_name)

        # Upgrade to head: all 25 indexes created, existing partials untouched.
        command.upgrade(cfg, "head")
        for index_name, table_name, expected_cols in EXPECTED_INDEXES:
            table_indexes = _get_table_indexes(engine, table_name)
            assert index_name in table_indexes
            assert table_indexes[index_name] == expected_cols
        for index_name, table_name in EXISTING_PARTIAL_INDEXES:
            assert index_name in _get_table_indexes(engine, table_name)

        # Idempotent upgrade (if_not_exists=True): re-running upgrade when indexes exist.
        command.stamp(cfg, BASE_REVISION)
        command.upgrade(cfg, "head")
        for index_name, table_name, expected_cols in EXPECTED_INDEXES:
            assert _get_table_indexes(engine, table_name)[index_name] == expected_cols

        # Downgrade -1: all 25 indexes removed, existing partials untouched.
        command.downgrade(cfg, "-1")
        for index_name, table_name, _ in EXPECTED_INDEXES:
            assert index_name not in _get_table_indexes(engine, table_name)
        for index_name, table_name in EXISTING_PARTIAL_INDEXES:
            assert index_name in _get_table_indexes(engine, table_name)

        # Idempotent downgrade (if_exists=True): re-running downgrade when indexes absent.
        head_rev = ScriptDirectory.from_config(cfg).get_current_head()
        assert head_rev is not None
        command.stamp(cfg, head_rev)
        command.downgrade(cfg, "-1")
        for index_name, table_name, _ in EXPECTED_INDEXES:
            assert index_name not in _get_table_indexes(engine, table_name)

        # Final upgrade back to head.
        command.upgrade(cfg, "head")
        for index_name, table_name, expected_cols in EXPECTED_INDEXES:
            table_indexes = _get_table_indexes(engine, table_name)
            assert index_name in table_indexes
            assert table_indexes[index_name] == expected_cols
    finally:
        engine.dispose()


def test_alembic_postgresql_offline_ddl_uses_concurrently():
    """PostgreSQL offline DDL uses CONCURRENTLY inside an autocommit block."""
    upgrade_buf = io.StringIO()
    upgrade_cfg = _make_alembic_config(
        sqlalchemy_url="postgresql://localhost/openrelik", output_buffer=upgrade_buf
    )
    command.upgrade(upgrade_cfg, f"{BASE_REVISION}:head", sql=True)
    upgrade_sql = upgrade_buf.getvalue()

    assert "COMMIT;" in upgrade_sql
    assert "BEGIN;" in upgrade_sql
    for index_name, table_name, cols in EXPECTED_INDEXES:
        col_list = ", ".join(cols)
        expected_stmt = (
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index_name} "
            f"ON {table_name} ({col_list});"
        )
        assert expected_stmt in upgrade_sql

    downgrade_buf = io.StringIO()
    downgrade_cfg = _make_alembic_config(
        sqlalchemy_url="postgresql://localhost/openrelik", output_buffer=downgrade_buf
    )
    command.downgrade(downgrade_cfg, "head:" + BASE_REVISION, sql=True)
    downgrade_sql = downgrade_buf.getvalue()

    assert "COMMIT;" in downgrade_sql
    assert "BEGIN;" in downgrade_sql
    for index_name, _, _ in EXPECTED_INDEXES:
        expected_stmt = f"DROP INDEX CONCURRENTLY IF EXISTS {index_name};"
        assert expected_stmt in downgrade_sql

    for partial_name, _ in EXISTING_PARTIAL_INDEXES:
        assert partial_name not in upgrade_sql
        assert partial_name not in downgrade_sql
