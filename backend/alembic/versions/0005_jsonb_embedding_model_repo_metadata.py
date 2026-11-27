"""JSONB columns, embedding model tracking, repository metadata, issue sync

- JSON -> JSONB so the columns can be queried (jsonb_object_keys) and indexed.
- users/issues.embedding_model records which model produced skill_vector;
  vectors from different models are never compared.
- repositories.pushed_at: real activity signal (last push on GitHub).
- issues.last_synced_at: when state/comments were last refreshed from GitHub.
- created_at / saved_at get database-side defaults.
- Existing vectors have unknown provenance, so they are cleared and the
  re-embed job regenerates them with a recorded model.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-27
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: Union[str, None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_JSON_COLUMNS = [
    ("users", "skill_json"),
    ("repositories", "topics"),
    ("issues", "labels"),
    ("issues", "required_skills"),
    ("saved_searches", "filters"),
]


def upgrade() -> None:
    for table, column in _JSON_COLUMNS:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE JSONB USING {column}::jsonb")
    # JSON 'null' literals become SQL NULL so `IS NULL` checks work.
    for table, column in _JSON_COLUMNS:
        op.execute(f"UPDATE {table} SET {column} = NULL WHERE {column} = 'null'::jsonb")

    op.add_column("users", sa.Column("embedding_model", sa.String(100), nullable=True))
    op.add_column("issues", sa.Column("embedding_model", sa.String(100), nullable=True))
    op.add_column("issues", sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("repositories", sa.Column("pushed_at", sa.DateTime(timezone=True), nullable=True))

    op.execute("UPDATE users SET skill_vector = NULL")
    op.execute("UPDATE issues SET skill_vector = NULL")

    op.alter_column("users", "created_at", server_default=sa.text("now()"))
    op.alter_column("saved_issues", "saved_at", server_default=sa.text("now()"))
    op.alter_column("saved_searches", "created_at", server_default=sa.text("now()"))

    op.create_index("ix_issues_embedding_model", "issues", ["embedding_model"])
    op.create_index(
        "ix_issues_last_synced_at",
        "issues",
        ["last_synced_at"],
        postgresql_where=sa.text("state = 'open'"),
    )
    op.create_index("ix_issues_labels_gin", "issues", ["labels"], postgresql_using="gin")


def downgrade() -> None:
    op.drop_index("ix_issues_labels_gin", table_name="issues")
    op.drop_index("ix_issues_last_synced_at", table_name="issues")
    op.drop_index("ix_issues_embedding_model", table_name="issues")
    op.alter_column("saved_searches", "created_at", server_default=None)
    op.alter_column("saved_issues", "saved_at", server_default=None)
    op.alter_column("users", "created_at", server_default=None)
    op.drop_column("repositories", "pushed_at")
    op.drop_column("issues", "last_synced_at")
    op.drop_column("issues", "embedding_model")
    op.drop_column("users", "embedding_model")
    for table, column in _JSON_COLUMNS:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE JSON USING {column}::json")
