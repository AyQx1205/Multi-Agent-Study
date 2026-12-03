"""transactional outbox: jobs table

Revision ID: 0005_jobs_outbox
Revises: 0004_learners_created_at_default
Create Date: 2026-12-02
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0005_jobs_outbox"
down_revision: Union[str, None] = "0004_learners_created_at_default"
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
        CREATE TABLE IF NOT EXISTS jobs (
            id           TEXT PRIMARY KEY,
            kind         TEXT NOT NULL,
            payload      {json_type} NOT NULL DEFAULT {json_default},
            status       TEXT NOT NULL DEFAULT 'pending',
            attempts     INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            run_after    {ts_type} NOT NULL,
            locked_at    {ts_type},
            error        TEXT,
            dedupe_key   TEXT,
            created_at   {ts_type} NOT NULL,
            updated_at   {ts_type} NOT NULL
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(status, run_after)"
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_jobs_dedupe
        ON jobs(dedupe_key) WHERE dedupe_key IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_jobs_dedupe")
    op.execute("DROP INDEX IF EXISTS idx_jobs_claim")
    op.execute("DROP TABLE IF EXISTS jobs")