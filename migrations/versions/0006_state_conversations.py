"""agent state snapshots + conversations

Revision ID: 0006_state_conversations
Revises: 0005_jobs_outbox
Create Date: 2026-12-02
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0006_state_conversations"
down_revision: Union[str, None] = "0005_jobs_outbox"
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
        CREATE TABLE IF NOT EXISTS agent_states (
            learner_id    TEXT NOT NULL,
            agent         TEXT NOT NULL,
            payload       {json_type} NOT NULL DEFAULT {json_default},
            last_event_at {ts_type},
            updated_at    {ts_type} NOT NULL,
            PRIMARY KEY (learner_id, agent)
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS conversations (
            id             TEXT PRIMARY KEY,
            learner_id     TEXT NOT NULL,
            role           TEXT NOT NULL,
            content        TEXT NOT NULL,
            correlation_id TEXT,
            created_at     {ts_type} NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_conversations_learner
        ON conversations(learner_id, created_at)
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_conversations_learner")
    op.execute("DROP TABLE IF EXISTS conversations")
    op.execute("DROP TABLE IF EXISTS agent_states")