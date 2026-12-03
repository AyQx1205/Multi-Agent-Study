"""human-in-the-loop: review tasks

Revision ID: 0007_review_tasks
Revises: 0006_state_conversations
Create Date: 2026-12-02
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0007_review_tasks"
down_revision: Union[str, None] = "0006_state_conversations"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _types() -> tuple[str, str, str]:
    if op.get_bind().dialect.name == "postgresql":
        return "TIMESTAMPTZ", "JSONB", "'{}'::jsonb"
    return "TEXT", "TEXT", "'{}'"


def upgrade() -> None:
    ts_type, json_type, json_default = _types()
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS review_tasks (
            id            TEXT PRIMARY KEY,
            run_id        TEXT NOT NULL,
            learner_id    TEXT NOT NULL,
            kind          TEXT NOT NULL DEFAULT 'tutor_answer',
            status        TEXT NOT NULL DEFAULT 'pending',
            payload       {json_type} NOT NULL DEFAULT {json_default},
            created_at    {ts_type} NOT NULL,
            decided_at    {ts_type},
            decided_by    TEXT,
            decision      TEXT,
            final_content TEXT
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_review_status
        ON review_tasks(status, created_at)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_review_learner
        ON review_tasks(learner_id, created_at)
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_review_learner")
    op.execute("DROP INDEX IF EXISTS idx_review_status")
    op.execute("DROP TABLE IF EXISTS review_tasks")