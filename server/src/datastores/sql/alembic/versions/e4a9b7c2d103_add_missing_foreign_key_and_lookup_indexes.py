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

"""Add missing foreign-key and lookup indexes

Revision ID: e4a9b7c2d103
Revises: c8d4f2a91e05
Create Date: 2026-12-10 13:15:00.000000

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e4a9b7c2d103"
down_revision: Union[str, None] = "c8d4f2a91e05"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    # UserRole
    ("ix_userrole_user_id_folder_id", "userrole", ["user_id", "folder_id"]),
    ("ix_userrole_user_id_file_id", "userrole", ["user_id", "file_id"]),
    ("ix_userrole_folder_id", "userrole", ["folder_id"]),
    ("ix_userrole_file_id", "userrole", ["file_id"]),
    # GroupRole and group_user_association_table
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


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            for name, table, columns in _INDEXES:
                op.create_index(
                    name,
                    table,
                    columns,
                    unique=False,
                    postgresql_concurrently=True,
                    if_not_exists=True,
                )
    else:
        for name, table, columns in _INDEXES:
            op.create_index(name, table, columns, unique=False, if_not_exists=True)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            for name, table, _ in reversed(_INDEXES):
                op.drop_index(
                    name,
                    table_name=table,
                    postgresql_concurrently=True,
                    if_exists=True,
                )
    else:
        for name, table, _ in reversed(_INDEXES):
            op.drop_index(name, table_name=table, if_exists=True)
