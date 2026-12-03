"""PostgreSQL 持久化实现（asyncpg）。

和 `app/store.py` 的 SQLite 版保持同一套语义：
- learners / knowledge_states / review_items / events 四张表；
- knowledge_states.version 是行修订号（只用于观测），并发控制靠 pg_advisory_xact_lock；
- events 以 id 为主键，重复写入自动忽略（至少一次投递，幂等消费）。

启动时可以通过 `PostgresStore.connect()` 自动建表；生产环境建议把
`SCHEMA_SQL` 交给 Alembic / yoyo 之类的迁移工具执行，而不是每次启动跑 DDL。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.accounts import AuditLogEntry, Classroom, Organization, Role, SessionRecord, User
from app.core.content import Attempt, Question, QuestionType
from app.core.errors import BootstrapAlreadyCompletedError, IdempotencyConflictError
from app.core.events import Event, EventType
from app.core.jobs import DEAD, DONE, PENDING, RUNNING, JobRecord
from app.core.learner_model import KnowledgeState, LearnerModel
from app.core.reviews import ReviewTask
from app.core.spaced_repetition import ReviewItem
from app.core.timeutil import ensure_utc, utcnow
from app.store import _question_signature

try:
    import asyncpg
except ImportError:  # pragma: no cover - 没装驱动时仍允许 SQLite 模式导入本模块
    asyncpg = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS learners (
    learner_id TEXT PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    metadata   JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS knowledge_states (
    learner_id    TEXT NOT NULL REFERENCES learners(learner_id) ON DELETE CASCADE,
    knowledge_id  TEXT NOT NULL,
    mastery       DOUBLE PRECISION NOT NULL,
    alpha         DOUBLE PRECISION NOT NULL DEFAULT 1,
    beta          DOUBLE PRECISION NOT NULL DEFAULT 9,
    attempts      INTEGER NOT NULL DEFAULT 0,
    correct_count INTEGER NOT NULL DEFAULT 0,
    streak        INTEGER NOT NULL DEFAULT 0,
    last_attempt  TIMESTAMPTZ,
    version       INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (learner_id, knowledge_id)
);

CREATE TABLE IF NOT EXISTS review_items (
    learner_id      TEXT NOT NULL REFERENCES learners(learner_id) ON DELETE CASCADE,
    knowledge_id    TEXT NOT NULL,
    easiness_factor DOUBLE PRECISION NOT NULL DEFAULT 2.5,
    interval_days   DOUBLE PRECISION NOT NULL DEFAULT 0,
    repetition      INTEGER NOT NULL DEFAULT 0,
    next_review     TIMESTAMPTZ NOT NULL,
    last_review     TIMESTAMPTZ,
    total_reviews   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (learner_id, knowledge_id)
);

CREATE TABLE IF NOT EXISTS events (
    id             TEXT PRIMARY KEY,
    type           TEXT NOT NULL,
    source         TEXT NOT NULL,
    learner_id     TEXT NOT NULL,
    correlation_id TEXT,
    timestamp      TIMESTAMPTZ NOT NULL,
    data           JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_events_learner ON events(learner_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_events_corr ON events(correlation_id);

CREATE TABLE IF NOT EXISTS questions (
    id           TEXT PRIMARY KEY,
    knowledge_id TEXT NOT NULL,
    grade        INTEGER NOT NULL,
    type         TEXT NOT NULL,
    stem         TEXT NOT NULL,
    options      JSONB NOT NULL DEFAULT '[]'::jsonb,
    answer       TEXT NOT NULL,
    accepted     JSONB NOT NULL DEFAULT '[]'::jsonb,
    explanation  TEXT NOT NULL DEFAULT '',
    difficulty   INTEGER NOT NULL DEFAULT 2,
    source       TEXT NOT NULL DEFAULT 'seed',
    version      INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_questions_knowledge ON questions(knowledge_id, grade);

CREATE TABLE IF NOT EXISTS attempts (
    id                 TEXT PRIMARY KEY,
    learner_id         TEXT NOT NULL,
    question_id        TEXT NOT NULL,
    knowledge_id       TEXT NOT NULL,
    answer             TEXT NOT NULL,
    is_correct         BOOLEAN NOT NULL,
    time_spent_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at         TIMESTAMPTZ NOT NULL,
    idempotency_key    TEXT,
    request_fingerprint TEXT
);
CREATE INDEX IF NOT EXISTS idx_attempts_learner ON attempts(learner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_attempts_question ON attempts(question_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_attempts_idem
    ON attempts(learner_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS organizations (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    slug       TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    org_id        TEXT NOT NULL,
    email         TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    display_name  TEXT NOT NULL,
    role          TEXT NOT NULL,
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL,
    UNIQUE (org_id, email)
);
CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);

CREATE TABLE IF NOT EXISTS classes (
    id         TEXT PRIMARY KEY,
    org_id     TEXT NOT NULL,
    name       TEXT NOT NULL,
    code       TEXT NOT NULL,
    teacher_id TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (org_id, code)
);

CREATE TABLE IF NOT EXISTS enrollments (
    class_id   TEXT NOT NULL,
    user_id    TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (class_id, user_id)
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON auth_sessions(user_id);

CREATE TABLE IF NOT EXISTS ws_tickets (
    ticket_hash TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL,
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_ws_tickets_user ON ws_tickets(user_id);

CREATE TABLE IF NOT EXISTS login_throttle (
    throttle_key TEXT PRIMARY KEY,
    failures     INTEGER NOT NULL DEFAULT 0,
    window_start TIMESTAMPTZ NOT NULL,
    locked_until TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id            TEXT PRIMARY KEY,
    org_id        TEXT,
    actor_user_id TEXT,
    action        TEXT NOT NULL,
    target_type   TEXT,
    target_id     TEXT,
    ip            TEXT,
    user_agent    TEXT,
    metadata      JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_org_created ON audit_logs(org_id, created_at);

CREATE TABLE IF NOT EXISTS jobs (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    payload      JSONB NOT NULL DEFAULT '{}'::jsonb,
    status       TEXT NOT NULL DEFAULT 'pending',
    attempts     INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    run_after    TIMESTAMPTZ NOT NULL,
    locked_at    TIMESTAMPTZ,
    error        TEXT,
    dedupe_key   TEXT,
    created_at   TIMESTAMPTZ NOT NULL,
    updated_at   TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(status, run_after);
CREATE UNIQUE INDEX IF NOT EXISTS uq_jobs_dedupe
    ON jobs(dedupe_key) WHERE dedupe_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS agent_states (
    learner_id    TEXT NOT NULL,
    agent         TEXT NOT NULL,
    payload       JSONB NOT NULL DEFAULT '{}'::jsonb,
    last_event_at TIMESTAMPTZ,
    updated_at    TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (learner_id, agent)
);

CREATE TABLE IF NOT EXISTS conversations (
    id             TEXT PRIMARY KEY,
    learner_id     TEXT NOT NULL,
    role           TEXT NOT NULL,
    content        TEXT NOT NULL,
    correlation_id TEXT,
    created_at     TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversations_learner
    ON conversations(learner_id, created_at);

CREATE TABLE IF NOT EXISTS review_tasks (
    id            TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL,
    learner_id    TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'tutor_answer',
    status        TEXT NOT NULL DEFAULT 'pending',
    payload       JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL,
    decided_at    TIMESTAMPTZ,
    decided_by    TEXT,
    decision      TEXT,
    final_content TEXT
);
CREATE INDEX IF NOT EXISTS idx_review_status ON review_tasks(status, created_at);
CREATE INDEX IF NOT EXISTS idx_review_learner ON review_tasks(learner_id, created_at);
"""


def _utc(value: datetime | None) -> datetime | None:
    """统一成 aware UTC。

    naive 值（历史数据 / 测试注入的时钟）按 UTC 解释；aware 值换算到 UTC。
    之前这里是 `value.replace(tzinfo=utc)`，会把本机 naive 时间原样标成 UTC，
    导致落库时间整体偏移一个时区。
    """
    return ensure_utc(value)


def advisory_key(learner_id: str) -> int:
    """稳定的 64-bit signed key，供 PostgreSQL advisory lock 使用。"""
    digest = hashlib.sha256(learner_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


# `/auth/bootstrap` 的全局锁：同一时刻只允许一个「系统首个管理员」事务。
BOOTSTRAP_LOCK_KEY = 20261029


def _rowcount(status: str) -> int:
    """把 asyncpg 的 'DELETE 3' 转成数字。"""
    try:
        return int(str(status).split()[-1])
    except (ValueError, IndexError):  # pragma: no cover - 防御性
        return 0


class PostgresStore:
    name = "postgres"

    def __init__(self, pool: Any) -> None:
        self.pool = pool

    @classmethod
    async def connect(
        cls,
        dsn: str,
        min_size: int = 1,
        max_size: int = 10,
        *,
        apply_schema: bool = True,
    ) -> PostgresStore:
        if asyncpg is None:
            raise RuntimeError(
                "asyncpg is not installed. Run: pip install -r requirements.txt"
            )
        pool = await asyncpg.create_pool(
            dsn=dsn,
            min_size=min_size,
            max_size=max_size,
            command_timeout=30,
        )
        store = cls(pool)
        if apply_schema:
            await store.apply_schema()
        logger.info("postgres connected (pool=%s..%s)", min_size, max_size)
        return store

    async def apply_schema(self) -> None:
        await self.pool.execute(SCHEMA_SQL)
        # 兼容已有 attempts 表（2026-10 之前的库没有幂等列）。
        await self.pool.execute(
            "ALTER TABLE attempts ADD COLUMN IF NOT EXISTS idempotency_key TEXT"
        )
        await self.pool.execute(
            "ALTER TABLE attempts ADD COLUMN IF NOT EXISTS request_fingerprint TEXT"
        )
        await self.pool.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_attempts_idem
            ON attempts(learner_id, idempotency_key)
            WHERE idempotency_key IS NOT NULL
            """
        )

    async def close(self) -> None:
        await self.pool.close()

    async def healthcheck(self) -> bool:
        async with self.pool.acquire() as conn:
            # 只 ping 不够：迁移没跑完时数据库可达但不能接流量。
            return bool(
                await conn.fetchval(
                    """
                    SELECT
                        to_regclass('public.attempts') IS NOT NULL
                        AND to_regclass('public.ws_tickets') IS NOT NULL
                        AND to_regclass('public.login_throttle') IS NOT NULL
                        AND to_regclass('public.audit_logs') IS NOT NULL
                    """
                )
            )

    # ── 学习者 ──
    async def save_model(self, model: LearnerModel) -> None:
        rows = [
            (
                model.learner_id,
                state.knowledge_id,
                state.mastery,
                state.alpha,
                state.beta,
                state.attempts,
                state.correct_count,
                state.streak,
                _utc(state.last_attempt),
            )
            for state in model.knowledge_states.values()
        ]
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    INSERT INTO learners(learner_id, created_at, metadata)
                    VALUES($1, now(), $2::jsonb)
                    ON CONFLICT (learner_id) DO UPDATE
                    SET metadata = excluded.metadata
                    """,
                    model.learner_id,
                    json.dumps(model.metadata, ensure_ascii=False, default=str),
                )
                if rows:
                    await conn.executemany(
                        """
                        INSERT INTO knowledge_states
                            (learner_id, knowledge_id, mastery, alpha, beta, attempts,
                             correct_count, streak, last_attempt, version)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,1)
                        ON CONFLICT (learner_id, knowledge_id) DO UPDATE SET
                            mastery=excluded.mastery,
                            alpha=excluded.alpha,
                            beta=excluded.beta,
                            attempts=excluded.attempts,
                            correct_count=excluded.correct_count,
                            streak=excluded.streak,
                            last_attempt=excluded.last_attempt,
                            version=knowledge_states.version+1
                        """,
                        rows,
                    )

    async def load_model(self, learner_id: str) -> LearnerModel | None:
        async with self.pool.acquire() as conn:
            exists = await conn.fetchval(
                "SELECT 1 FROM learners WHERE learner_id=$1", learner_id
            )
            if not exists:
                return None
            rows = await conn.fetch(
                "SELECT * FROM knowledge_states WHERE learner_id=$1", learner_id
            )

        model = LearnerModel(learner_id)
        for row in rows:
            model.knowledge_states[row["knowledge_id"]] = KnowledgeState(
                knowledge_id=row["knowledge_id"],
                mastery=row["mastery"],
                alpha=row["alpha"],
                beta=row["beta"],
                attempts=row["attempts"],
                correct_count=row["correct_count"],
                streak=row["streak"],
                last_attempt=ensure_utc(row["last_attempt"]),
            )
        return model

    async def _load_model_conn(
        self, conn: Any, learner_id: str
    ) -> LearnerModel | None:
        exists = await conn.fetchval(
            "SELECT 1 FROM learners WHERE learner_id=$1", learner_id
        )
        if not exists:
            return None
        rows = await conn.fetch(
            "SELECT * FROM knowledge_states WHERE learner_id=$1", learner_id
        )
        model = LearnerModel(learner_id)
        for row in rows:
            model.knowledge_states[row["knowledge_id"]] = KnowledgeState(
                knowledge_id=row["knowledge_id"],
                mastery=row["mastery"],
                alpha=row["alpha"],
                beta=row["beta"],
                attempts=row["attempts"],
                correct_count=row["correct_count"],
                streak=row["streak"],
                last_attempt=ensure_utc(row["last_attempt"]),
            )
        return model

    async def _load_reviews_conn(
        self, conn: Any, learner_id: str
    ) -> dict[str, ReviewItem]:
        rows = await conn.fetch(
            "SELECT * FROM review_items WHERE learner_id=$1", learner_id
        )
        result: dict[str, ReviewItem] = {}
        for row in rows:
            result[row["knowledge_id"]] = ReviewItem(
                knowledge_id=row["knowledge_id"],
                easiness_factor=row["easiness_factor"],
                interval_days=row["interval_days"],
                repetition=row["repetition"],
                next_review=ensure_utc(row["next_review"]) or utcnow(),
                last_review=ensure_utc(row["last_review"]),
                total_reviews=row["total_reviews"],
            )
        return result

    async def _save_model_conn(self, conn: Any, model: LearnerModel) -> None:
        rows = [
            (
                model.learner_id,
                state.knowledge_id,
                state.mastery,
                state.alpha,
                state.beta,
                state.attempts,
                state.correct_count,
                state.streak,
                _utc(state.last_attempt),
            )
            for state in model.knowledge_states.values()
        ]
        await conn.execute(
            """
            INSERT INTO learners(learner_id, created_at, metadata)
            VALUES($1, now(), $2::jsonb)
            ON CONFLICT (learner_id) DO UPDATE
            SET metadata = excluded.metadata
            """,
            model.learner_id,
            json.dumps(model.metadata, ensure_ascii=False, default=str),
        )
        if rows:
            await conn.executemany(
                """
                INSERT INTO knowledge_states
                    (learner_id, knowledge_id, mastery, alpha, beta, attempts,
                     correct_count, streak, last_attempt, version)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,1)
                ON CONFLICT (learner_id, knowledge_id) DO UPDATE SET
                    mastery=excluded.mastery,
                    alpha=excluded.alpha,
                    beta=excluded.beta,
                    attempts=excluded.attempts,
                    correct_count=excluded.correct_count,
                    streak=excluded.streak,
                    last_attempt=excluded.last_attempt,
                    version=knowledge_states.version+1
                """,
                rows,
            )

    async def _save_reviews_conn(
        self, conn: Any, learner_id: str, items: dict[str, ReviewItem]
    ) -> None:
        await conn.execute("DELETE FROM review_items WHERE learner_id=$1", learner_id)
        if items:
            await conn.executemany(
                """
                INSERT INTO review_items
                    (learner_id, knowledge_id, easiness_factor, interval_days,
                     repetition, next_review, last_review, total_reviews)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                """,
                [
                    (
                        learner_id,
                        item.knowledge_id,
                        item.easiness_factor,
                        item.interval_days,
                        item.repetition,
                        _utc(item.next_review),
                        _utc(item.last_review),
                        item.total_reviews,
                    )
                    for item in items.values()
                ],
            )

    async def _append_events_conn(self, conn: Any, events: list[Event]) -> None:
        if not events:
            return
        await conn.executemany(
            """
            INSERT INTO events
                (id, type, source, learner_id, correlation_id, timestamp, data)
            VALUES($1,$2,$3,$4,$5,$6,$7::jsonb)
            ON CONFLICT (id) DO NOTHING
            """,
            [
                (
                    event.id,
                    event.type.value,
                    event.source,
                    event.learner_id,
                    event.correlation_id,
                    _utc(event.timestamp),
                    json.dumps(event.data, ensure_ascii=False, default=str),
                )
                for event in events
            ],
        )

    async def submit_transaction(
        self,
        learner_id: str,
        idempotency_key: str | None,
        request_fingerprint: str | None,
        build: Callable[
            [LearnerModel, dict[str, ReviewItem]],
            Awaitable[tuple[Attempt, list[Event]]],
        ],
        jobs: list[JobRecord] | None = None,
        snapshot: Callable[[], dict[str, dict]] | None = None,
    ) -> tuple[Attempt, list[Event], bool]:
        """单事务完成幂等检查、attempt、mastery、review、events。

        `pg_advisory_xact_lock` 以 learner_id 为粒度串行化同一学生的提交；
        锁随事务自动释放，不需要额外连接。
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock($1)", advisory_key(learner_id)
                )

                if idempotency_key:
                    row = await conn.fetchrow(
                        "SELECT * FROM attempts WHERE learner_id=$1 AND idempotency_key=$2",
                        learner_id,
                        idempotency_key,
                    )
                    if row is not None:
                        existing = self._attempt_from_row(row)
                        if existing.request_fingerprint != request_fingerprint:
                            raise IdempotencyConflictError(idempotency_key)
                        return existing, [], True

                model = await self._load_model_conn(conn, learner_id)
                if model is None:
                    model = LearnerModel(learner_id)
                reviews = await self._load_reviews_conn(conn, learner_id)
                attempt, events = await build(model, reviews)

                status = await conn.execute(
                    """
                    INSERT INTO attempts
                        (id, learner_id, question_id, knowledge_id, answer,
                         is_correct, time_spent_seconds, created_at,
                         idempotency_key, request_fingerprint)
                    VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                    ON CONFLICT DO NOTHING
                    """,
                    attempt.id,
                    attempt.learner_id,
                    attempt.question_id,
                    attempt.knowledge_id,
                    attempt.answer,
                    attempt.is_correct,
                    attempt.time_spent_seconds,
                    _utc(attempt.created_at),
                    attempt.idempotency_key,
                    attempt.request_fingerprint,
                )
                if status == "INSERT 0 0":
                    if idempotency_key:
                        row = await conn.fetchrow(
                            "SELECT * FROM attempts WHERE learner_id=$1 AND idempotency_key=$2",
                            learner_id,
                            idempotency_key,
                        )
                        if row is not None:
                            existing = self._attempt_from_row(row)
                            if existing.request_fingerprint == request_fingerprint:
                                return existing, [], True
                    raise IdempotencyConflictError(idempotency_key or attempt.id)

                await self._save_model_conn(conn, model)
                await self._save_reviews_conn(conn, learner_id, reviews)
                await self._append_events_conn(conn, events)
                if jobs:
                    await self._insert_jobs_conn(conn, jobs)
                if snapshot is not None:
                    await self._save_agent_states_conn(
                        conn,
                        learner_id,
                        snapshot(),
                        _utc(attempt.created_at),
                    )
                return attempt, events, False

    # ── 后台任务（outbox + worker） ──
    @staticmethod
    def _job_from_row(row: Any) -> JobRecord:
        # asyncpg 把 JSONB 解码成字符串，这里统一转回 dict
        raw = row["payload"]
        payload = json.loads(raw) if isinstance(raw, str) else (raw or {})
        return JobRecord(
            id=row["id"],
            kind=row["kind"],
            payload=payload,
            status=row["status"],
            attempts=row["attempts"],
            max_attempts=row["max_attempts"],
            run_after=row["run_after"],
            locked_at=row["locked_at"],
            error=row["error"],
            dedupe_key=row["dedupe_key"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _job_values(job: JobRecord) -> tuple:
        return (
            job.id,
            job.kind,
            json.dumps(job.payload, ensure_ascii=False, default=str),
            job.status,
            job.attempts,
            job.max_attempts,
            _utc(job.run_after),
            _utc(job.locked_at),
            job.error,
            job.dedupe_key,
            _utc(job.created_at),
            _utc(job.updated_at),
        )

    _JOB_INSERT_SQL = """
        INSERT INTO jobs
            (id, kind, payload, status, attempts, max_attempts,
             run_after, locked_at, error, dedupe_key, created_at, updated_at)
        VALUES($1,$2,$3::jsonb,$4,$5,$6,$7,$8,$9,$10,$11,$12)
        ON CONFLICT DO NOTHING
        RETURNING id
    """

    async def _insert_jobs_conn(self, conn: Any, jobs: list[JobRecord]) -> int:
        inserted = 0
        for job in jobs:
            row = await conn.fetchval(self._JOB_INSERT_SQL, *self._job_values(job))
            inserted += 1 if row else 0
        return inserted

    async def enqueue_jobs(self, jobs: list[JobRecord]) -> int:
        if not jobs:
            return 0
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                return await self._insert_jobs_conn(conn, jobs)

    async def claim_jobs(
        self, limit: int, now: datetime, stale_after_seconds: int = 600
    ) -> list[JobRecord]:
        current = _utc(now)
        stale = _utc(now - timedelta(seconds=stale_after_seconds))
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    UPDATE jobs
                    SET status=$1, error=COALESCE(error, 'stale worker: exceeded max attempts'),
                        updated_at=$2
                    WHERE status=$3 AND attempts >= max_attempts
                      AND locked_at IS NOT NULL AND locked_at <= $4
                    """,
                    DEAD,
                    current,
                    RUNNING,
                    stale,
                )
                rows = await conn.fetch(
                    """
                    WITH due AS (
                        SELECT id FROM jobs
                        WHERE attempts < max_attempts
                          AND (
                                (status='pending' AND run_after <= $1)
                             OR (status='running' AND locked_at IS NOT NULL
                                 AND locked_at <= $2)
                          )
                        ORDER BY run_after
                        LIMIT $3
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE jobs j
                    SET status='running', attempts=j.attempts+1,
                        locked_at=$1, updated_at=$1
                    FROM due
                    WHERE j.id = due.id
                    RETURNING j.*
                    """,
                    current,
                    stale,
                    max(1, limit),
                )
        return [self._job_from_row(row) for row in rows]

    async def finish_job(
        self, job_id: str, status: str, error: str | None = None
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE jobs SET status=$1, locked_at=NULL, error=$2, updated_at=$3 WHERE id=$4",
                status,
                error,
                datetime.now(UTC),
                job_id,
            )

    async def reschedule_job(
        self, job_id: str, run_after: datetime, error: str | None = None
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE jobs
                SET status=$1, locked_at=NULL, run_after=$2, error=$3, updated_at=$4
                WHERE id=$5
                """,
                PENDING,
                _utc(run_after),
                error,
                datetime.now(UTC),
                job_id,
            )

    async def job_stats(self) -> dict[str, int]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")
        stats = {row["status"]: int(row["n"]) for row in rows}
        for status in (PENDING, RUNNING, DONE, DEAD):
            stats.setdefault(status, 0)
        return stats

    async def list_due_review_learners(self, now: datetime, limit: int = 50) -> list[str]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT DISTINCT learner_id FROM review_items
                WHERE next_review <= $1
                LIMIT $2
                """,
                _utc(now),
                max(1, limit),
            )
        return [row["learner_id"] for row in rows]

    # ── Agent 状态快照 / 对话 ──
    async def _save_agent_states_conn(
        self,
        conn: Any,
        learner_id: str,
        states: dict[str, dict],
        last_event_at: datetime | None = None,
    ) -> None:
        if not states:
            return
        now = datetime.now(UTC)
        event_at = _utc(last_event_at) or now
        await conn.executemany(
            """
            INSERT INTO agent_states
                (learner_id, agent, payload, last_event_at, updated_at)
            VALUES($1,$2,$3::jsonb,$4,$5)
            ON CONFLICT (learner_id, agent) DO UPDATE SET
                payload=excluded.payload,
                last_event_at=excluded.last_event_at,
                updated_at=excluded.updated_at
            """,
            [
                (
                    learner_id,
                    agent,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    event_at,
                    now,
                )
                for agent, payload in states.items()
            ],
        )

    async def save_agent_states(
        self, learner_id: str, states: dict[str, dict], last_event_at: Any = None
    ) -> None:
        if not states:
            return
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await self._save_agent_states_conn(
                    conn, learner_id, states, _utc(last_event_at)
                )

    async def load_agent_states(self, learner_id: str) -> dict[str, dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT agent, payload FROM agent_states WHERE learner_id=$1",
                learner_id,
            )
        result: dict[str, dict] = {}
        for row in rows:
            raw = row["payload"]
            result[row["agent"]] = json.loads(raw) if isinstance(raw, str) else (raw or {})
        return result

    async def append_conversation(
        self,
        learner_id: str,
        role: str,
        content: str,
        correlation_id: str | None = None,
        created_at: Any = None,
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO conversations
                    (id, learner_id, role, content, correlation_id, created_at)
                VALUES($1,$2,$3,$4,$5,$6)
                """,
                uuid.uuid4().hex,
                learner_id,
                role,
                content,
                correlation_id,
                _utc(created_at) or datetime.now(UTC),
            )

    async def list_conversations(self, learner_id: str, limit: int = 20) -> list[dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT role, content, correlation_id, created_at
                FROM conversations
                WHERE learner_id=$1
                ORDER BY created_at DESC, id DESC
                LIMIT $2
                """,
                learner_id,
                max(1, min(limit, 200)),
            )
        return [
            {
                "role": row["role"],
                "content": row["content"],
                "correlation_id": row["correlation_id"],
                "created_at": row["created_at"].isoformat(),
            }
            for row in reversed(rows)
        ]

    # ── 人在环：复核任务 ──
    @staticmethod
    def _review_from_row(row: Any) -> ReviewTask:
        raw = row["payload"]
        payload = json.loads(raw) if isinstance(raw, str) else (raw or {})
        return ReviewTask(
            id=row["id"],
            run_id=row["run_id"],
            learner_id=row["learner_id"],
            kind=row["kind"],
            status=row["status"],
            payload=payload,
            created_at=row["created_at"],
            decided_at=row["decided_at"],
            decided_by=row["decided_by"],
            decision=row["decision"],
            final_content=row["final_content"],
        )

    async def create_review_task(self, task: ReviewTask) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO review_tasks
                    (id, run_id, learner_id, kind, status, payload, created_at,
                     decided_at, decided_by, decision, final_content)
                VALUES($1,$2,$3,$4,$5,$6::jsonb,$7,$8,$9,$10,$11)
                """,
                task.id,
                task.run_id,
                task.learner_id,
                task.kind,
                task.status,
                json.dumps(task.payload, ensure_ascii=False, default=str),
                _utc(task.created_at),
                _utc(task.decided_at),
                task.decided_by,
                task.decision,
                task.final_content,
            )

    async def get_review_task(self, task_id: str) -> ReviewTask | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM review_tasks WHERE id=$1", task_id)
        return self._review_from_row(row) if row else None

    async def list_review_tasks(
        self,
        status: str | None = "pending",
        limit: int = 50,
        learner_ids: list[str] | None = None,
    ) -> list[ReviewTask]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            params.append(status)
            clauses.append(f"status=${len(params)}")
        if learner_ids is not None:
            if not learner_ids:
                return []
            params.append(learner_ids)
            clauses.append(f"learner_id = ANY(${len(params)}::text[])")
        params.append(max(1, min(limit, 500)))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT * FROM review_tasks {where}
                ORDER BY created_at DESC, id DESC
                LIMIT ${len(params)}
                """,
                *params,
            )
        return [self._review_from_row(row) for row in rows]

    async def decide_review_task(
        self,
        task_id: str,
        *,
        status: str,
        decision: str,
        final_content: str | None,
        decided_by: str | None,
    ) -> bool:
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE review_tasks
                SET status=$1, decision=$2, final_content=$3, decided_by=$4, decided_at=$5
                WHERE id=$6 AND status='pending'
                """,
                status,
                decision,
                final_content,
                decided_by,
                datetime.now(UTC),
                task_id,
            )
        return result == "UPDATE 1"

    async def count_review_tasks(self, status: str = "pending") -> int:
        async with self.pool.acquire() as conn:
            return int(
                await conn.fetchval(
                    "SELECT COUNT(*) FROM review_tasks WHERE status=$1", status
                )
                or 0
            )

    async def purge_jobs(self, before: datetime) -> int:
        """只删已经结束（done/dead）且足够老的任务，pending/running 一律不动。"""
        async with self.pool.acquire() as conn:
            status = await conn.execute(
                """
                DELETE FROM jobs
                WHERE status IN ('done', 'dead') AND updated_at < $1
                """,
                _utc(before),
            )
        return _rowcount(status)

    async def review_stats(self) -> dict[str, Any]:
        """复核运行情况：各状态计数、决策分布、人工处理时延、拦截率。"""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT status, COUNT(*) AS n FROM review_tasks GROUP BY status"
            )
            latencies = await conn.fetch(
                """
                SELECT EXTRACT(EPOCH FROM (decided_at - created_at)) AS seconds
                FROM review_tasks
                WHERE decided_at IS NOT NULL
                """
            )
            student_turns = int(
                await conn.fetchval(
                    "SELECT COUNT(*) FROM conversations WHERE role='student'"
                )
                or 0
            )

        by_status = {row["status"]: int(row["n"]) for row in rows}
        total = sum(by_status.values())
        values = sorted(float(row["seconds"] or 0.0) for row in latencies)
        decided = len(values) or sum(
            by_status.get(status, 0)
            for status in ("approved", "edited", "rejected", "timeout")
        )

        def share(status: str) -> float:
            return round(by_status.get(status, 0) / decided, 4) if decided else 0.0

        return {
            "total": total,
            "pending": by_status.get("pending", 0),
            "by_status": by_status,
            "decided": decided,
            "approval_rate": share("approved"),
            "edit_rate": share("edited"),
            "reject_rate": share("rejected"),
            "timeout_rate": share("timeout"),
            "student_turns": student_turns,
            "intercept_rate": round(total / student_turns, 4) if student_turns else 0.0,
            "avg_decision_seconds": (
                round(sum(values) / len(values), 1) if values else None
            ),
            "median_decision_seconds": (
                round(values[len(values) // 2], 1) if values else None
            ),
        }

    # ── 组织 / 用户 / 班级 / 会话 ──
    @staticmethod
    def _organization_from_row(row: Any) -> Organization:
        return Organization(
            id=row["id"], name=row["name"], slug=row["slug"], created_at=row["created_at"]
        )

    @staticmethod
    def _user_from_row(row: Any) -> User:
        return User(
            id=row["id"],
            org_id=row["org_id"],
            email=row["email"],
            display_name=row["display_name"],
            role=Role(row["role"]),
            is_active=bool(row["is_active"]),
            created_at=row["created_at"],
        )

    @staticmethod
    def _class_from_row(row: Any) -> Classroom:
        return Classroom(
            id=row["id"],
            org_id=row["org_id"],
            name=row["name"],
            code=row["code"],
            teacher_id=row["teacher_id"],
            created_at=row["created_at"],
        )

    async def count_users(self) -> int:
        async with self.pool.acquire() as conn:
            return int(await conn.fetchval("SELECT COUNT(*) FROM users") or 0)

    async def create_organization(self, name: str, slug: str) -> Organization:
        org = Organization(
            id=str(uuid.uuid4()), name=name, slug=slug, created_at=datetime.now(UTC)
        )
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO organizations(id, name, slug, created_at) VALUES($1,$2,$3,$4)",
                    org.id,
                    org.name,
                    org.slug,
                    org.created_at,
                )
        except Exception as exc:
            if asyncpg is not None and isinstance(exc, asyncpg.UniqueViolationError):
                raise ValueError("organization slug already exists") from exc
            raise
        return org

    async def get_organization(self, org_id: str) -> Organization | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM organizations WHERE id=$1", org_id)
        return self._organization_from_row(row) if row else None

    async def get_organization_by_slug(self, slug: str) -> Organization | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM organizations WHERE slug=$1", slug)
        return self._organization_from_row(row) if row else None

    async def create_user(
        self,
        org_id: str,
        email: str,
        password_hash: str,
        display_name: str,
        role: Role,
    ) -> User:
        user = User(
            id=str(uuid.uuid4()),
            org_id=org_id,
            email=email.lower().strip(),
            display_name=display_name,
            role=role,
            created_at=datetime.now(UTC),
        )
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO users
                        (id, org_id, email, password_hash, display_name, role,
                         is_active, created_at)
                    VALUES($1,$2,$3,$4,$5,$6,$7,$8)
                    """,
                    user.id,
                    user.org_id,
                    user.email,
                    password_hash,
                    user.display_name,
                    user.role.value,
                    user.is_active,
                    user.created_at,
                )
        except Exception as exc:
            if asyncpg is not None and isinstance(exc, asyncpg.UniqueViolationError):
                raise ValueError("user already exists in this organization") from exc
            raise
        return user

    async def create_organization_with_admin(
        self,
        name: str,
        slug: str,
        email: str,
        password_hash: str,
        display_name: str,
        *,
        require_no_users: bool = False,
    ) -> tuple[Organization, User]:
        """单事务创建组织 + 首个管理员；`require_no_users` 用 advisory lock 防并发。"""
        org = Organization(
            id=str(uuid.uuid4()), name=name, slug=slug, created_at=datetime.now(UTC)
        )
        user = User(
            id=str(uuid.uuid4()),
            org_id=org.id,
            email=email.lower().strip(),
            display_name=display_name,
            role=Role.ADMIN,
            created_at=datetime.now(UTC),
        )
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction():
                    if require_no_users:
                        await conn.execute(
                            "SELECT pg_advisory_xact_lock($1)", BOOTSTRAP_LOCK_KEY
                        )
                        if await conn.fetchval("SELECT COUNT(*) FROM users"):
                            raise BootstrapAlreadyCompletedError(
                                "bootstrap already completed"
                            )
                    await conn.execute(
                        "INSERT INTO organizations(id, name, slug, created_at) VALUES($1,$2,$3,$4)",
                        org.id,
                        org.name,
                        org.slug,
                        org.created_at,
                    )
                    await conn.execute(
                        """
                        INSERT INTO users
                            (id, org_id, email, password_hash, display_name, role,
                             is_active, created_at)
                        VALUES($1,$2,$3,$4,$5,$6,$7,$8)
                        """,
                        user.id,
                        user.org_id,
                        user.email,
                        password_hash,
                        user.display_name,
                        user.role.value,
                        user.is_active,
                        user.created_at,
                    )
        except Exception as exc:
            if isinstance(exc, BootstrapAlreadyCompletedError):
                raise
            if asyncpg is not None and isinstance(exc, asyncpg.UniqueViolationError):
                raise ValueError("organization or admin already exists") from exc
            raise
        return org, user

    async def get_user_by_id(self, user_id: str) -> User | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM users WHERE id=$1", user_id)
        return self._user_from_row(row) if row else None

    async def get_user_by_email(self, org_id: str, email: str) -> User | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM users WHERE org_id=$1 AND email=$2",
                org_id,
                email.lower().strip(),
            )
        return self._user_from_row(row) if row else None

    async def get_user_credentials(self, org_id: str, email: str) -> tuple[User, str] | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM users WHERE org_id=$1 AND email=$2",
                org_id,
                email.lower().strip(),
            )
        if row is None:
            return None
        return self._user_from_row(row), row["password_hash"]

    async def list_users(self, org_id: str) -> list[User]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM users WHERE org_id=$1 ORDER BY created_at, id", org_id
            )
        return [self._user_from_row(row) for row in rows]

    async def create_class(
        self, org_id: str, name: str, code: str, teacher_id: str | None = None
    ) -> Classroom:
        classroom = Classroom(
            id=str(uuid.uuid4()),
            org_id=org_id,
            name=name,
            code=code.strip().upper(),
            teacher_id=teacher_id,
            created_at=datetime.now(UTC),
        )
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO classes(id, org_id, name, code, teacher_id, created_at)
                    VALUES($1,$2,$3,$4,$5,$6)
                    """,
                    classroom.id,
                    classroom.org_id,
                    classroom.name,
                    classroom.code,
                    classroom.teacher_id,
                    classroom.created_at,
                )
        except Exception as exc:
            if asyncpg is not None and isinstance(exc, asyncpg.UniqueViolationError):
                raise ValueError("class code already exists in this organization") from exc
            raise
        return classroom

    async def get_class(self, class_id: str) -> Classroom | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM classes WHERE id=$1", class_id)
        return self._class_from_row(row) if row else None

    async def get_class_by_code(self, org_id: str, code: str) -> Classroom | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM classes WHERE org_id=$1 AND code=$2",
                org_id,
                code.strip().upper(),
            )
        return self._class_from_row(row) if row else None

    async def list_classes_for_user(self, user: User) -> list[Classroom]:
        async with self.pool.acquire() as conn:
            if user.role is Role.ADMIN:
                rows = await conn.fetch(
                    "SELECT * FROM classes WHERE org_id=$1 ORDER BY created_at, id",
                    user.org_id,
                )
            elif user.role is Role.TEACHER:
                rows = await conn.fetch(
                    "SELECT * FROM classes WHERE org_id=$1 AND teacher_id=$2 "
                    "ORDER BY created_at, id",
                    user.org_id,
                    user.id,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT c.* FROM classes c
                    JOIN enrollments e ON e.class_id=c.id
                    WHERE c.org_id=$1 AND e.user_id=$2
                    ORDER BY c.created_at, c.id
                    """,
                    user.org_id,
                    user.id,
                )
        return [self._class_from_row(row) for row in rows]

    async def add_enrollment(self, class_id: str, user_id: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO enrollments(class_id, user_id, created_at)
                VALUES($1,$2,$3)
                ON CONFLICT (class_id, user_id) DO NOTHING
                """,
                class_id,
                user_id,
                datetime.now(UTC),
            )

    async def list_class_students(self, class_id: str) -> list[User]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT u.* FROM users u
                JOIN enrollments e ON e.user_id=u.id
                WHERE e.class_id=$1
                ORDER BY u.display_name, u.id
                """,
                class_id,
            )
        return [self._user_from_row(row) for row in rows]

    async def user_in_org(self, user_id: str, org_id: str) -> bool:
        async with self.pool.acquire() as conn:
            return bool(
                await conn.fetchval(
                    "SELECT 1 FROM users WHERE id=$1 AND org_id=$2", user_id, org_id
                )
            )

    async def is_teacher_of_student(self, teacher_id: str, student_id: str) -> bool:
        async with self.pool.acquire() as conn:
            return bool(
                await conn.fetchval(
                    """
                    SELECT 1 FROM classes c
                    JOIN enrollments e ON e.class_id=c.id
                    WHERE c.teacher_id=$1 AND e.user_id=$2
                    """,
                    teacher_id,
                    student_id,
                )
            )

    # ── 会话 ──
    async def create_session(
        self, token_hash: str, user_id: str, created_at: datetime, expires_at: datetime
    ) -> SessionRecord:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO auth_sessions(token_hash, user_id, created_at, expires_at)
                VALUES($1,$2,$3,$4)
                """,
                token_hash,
                user_id,
                _utc(created_at),
                _utc(expires_at),
            )
        return SessionRecord(
            token_hash=token_hash,
            user_id=user_id,
            created_at=created_at,
            expires_at=expires_at,
        )

    async def get_session(self, token_hash: str) -> SessionRecord | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM auth_sessions WHERE token_hash=$1", token_hash
            )
        if row is None:
            return None
        return SessionRecord(
            token_hash=row["token_hash"],
            user_id=row["user_id"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
            revoked_at=row["revoked_at"],
        )

    async def revoke_session(self, token_hash: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE auth_sessions SET revoked_at=$1 WHERE token_hash=$2",
                datetime.now(UTC),
                token_hash,
            )

    async def has_active_session(self, user_id: str, now: datetime) -> bool:
        """该用户是否还有未撤销、未过期、且账号仍启用的会话。"""
        async with self.pool.acquire() as conn:
            row = await conn.fetchval(
                """
                SELECT 1 FROM auth_sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.user_id=$1 AND s.revoked_at IS NULL
                  AND u.is_active AND s.expires_at > $2
                LIMIT 1
                """,
                user_id,
                _utc(now),
            )
        return bool(row)

    async def purge_expired(
        self, now: datetime, throttle_before: datetime
    ) -> dict[str, int]:
        """删除过期/已撤销的会话、已用/过期的 WS ticket、失效的登录限流记录。"""
        current = _utc(now)
        stale = _utc(throttle_before)
        counts: dict[str, int] = {}
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                status = await conn.execute(
                    """
                    DELETE FROM auth_sessions
                    WHERE expires_at <= $1
                       OR (revoked_at IS NOT NULL AND revoked_at <= $1)
                    """,
                    current,
                )
                counts["auth_sessions"] = _rowcount(status)
                status = await conn.execute(
                    "DELETE FROM ws_tickets WHERE used_at IS NOT NULL OR expires_at <= $1",
                    current,
                )
                counts["ws_tickets"] = _rowcount(status)
                status = await conn.execute(
                    """
                    DELETE FROM login_throttle
                    WHERE window_start <= $1
                      AND (locked_until IS NULL OR locked_until <= $2)
                    """,
                    stale,
                    current,
                )
                counts["login_throttle"] = _rowcount(status)
        return counts

    async def purge_history(self, before: datetime) -> dict[str, int]:
        """按留存策略删除历史事件与答题记录（默认不启用）。"""
        cutoff = _utc(before)
        counts: dict[str, int] = {}
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                status = await conn.execute("DELETE FROM events WHERE timestamp < $1", cutoff)
                counts["events"] = _rowcount(status)
                status = await conn.execute(
                    "DELETE FROM attempts WHERE created_at < $1", cutoff
                )
                counts["attempts"] = _rowcount(status)
        return counts

    # ── WebSocket 一次性 ticket ──
    async def create_ws_ticket(
        self,
        ticket_hash: str,
        user_id: str,
        created_at: datetime,
        expires_at: datetime,
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ws_tickets(ticket_hash, user_id, created_at, expires_at)
                VALUES ($1,$2,$3,$4)
                """,
                ticket_hash,
                user_id,
                _utc(created_at),
                _utc(expires_at),
            )

    async def consume_ws_ticket(self, ticket_hash: str, now: datetime) -> str | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE ws_tickets
                SET used_at=$2
                WHERE ticket_hash=$1 AND used_at IS NULL AND expires_at > $2
                RETURNING user_id
                """,
                ticket_hash,
                _utc(now),
            )
        return row["user_id"] if row is not None else None

    # ── 登录限流 ──
    async def login_locked_until(self, throttle_key: str, now: datetime) -> datetime | None:
        async with self.pool.acquire() as conn:
            locked_until = await conn.fetchval(
                "SELECT locked_until FROM login_throttle WHERE throttle_key=$1",
                throttle_key,
            )
        return locked_until if locked_until is not None and locked_until > now else None

    async def record_login_failure(
        self,
        throttle_key: str,
        now: datetime,
        *,
        window_seconds: int,
        max_failures: int,
        lock_seconds: int,
    ) -> datetime | None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock($1)",
                    advisory_key(f"login:{throttle_key}"),
                )
                row = await conn.fetchrow(
                    "SELECT * FROM login_throttle WHERE throttle_key=$1",
                    throttle_key,
                )
                window_start = now
                failures = 1
                if row is not None:
                    previous = row["window_start"]
                    if previous.tzinfo is None:
                        previous = previous.replace(tzinfo=UTC)
                    if previous > now - timedelta(seconds=window_seconds):
                        window_start = previous
                        failures = int(row["failures"]) + 1
                locked_until = (
                    now + timedelta(seconds=lock_seconds)
                    if failures >= max_failures
                    else None
                )
                await conn.execute(
                    """
                    INSERT INTO login_throttle(throttle_key, failures, window_start, locked_until)
                    VALUES ($1,$2,$3,$4)
                    ON CONFLICT (throttle_key) DO UPDATE SET
                        failures=excluded.failures,
                        window_start=excluded.window_start,
                        locked_until=excluded.locked_until
                    """,
                    throttle_key,
                    failures,
                    _utc(window_start),
                    _utc(locked_until),
                )
        return locked_until

    async def reset_login_failures(self, throttle_key: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM login_throttle WHERE throttle_key=$1", throttle_key
            )

    # ── 审计日志 ──
    async def append_audit_log(self, entry: AuditLogEntry) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO audit_logs
                    (id, org_id, actor_user_id, action, target_type, target_id,
                     ip, user_agent, metadata, created_at)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10)
                ON CONFLICT (id) DO NOTHING
                """,
                entry.id,
                entry.org_id,
                entry.actor_user_id,
                entry.action,
                entry.target_type,
                entry.target_id,
                entry.ip,
                entry.user_agent,
                json.dumps(entry.metadata, ensure_ascii=False, default=str),
                _utc(entry.created_at),
            )

    async def list_audit_logs(self, org_id: str, limit: int = 100) -> list[AuditLogEntry]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM audit_logs
                WHERE org_id=$1
                ORDER BY created_at DESC, id DESC
                LIMIT $2
                """,
                org_id,
                max(1, min(limit, 500)),
            )
        return [
            AuditLogEntry(
                id=row["id"],
                org_id=row["org_id"],
                actor_user_id=row["actor_user_id"],
                action=row["action"],
                target_type=row["target_type"],
                target_id=row["target_id"],
                ip=row["ip"],
                user_agent=row["user_agent"],
                metadata=(
                    json.loads(row["metadata"])
                    if isinstance(row["metadata"], str)
                    else row["metadata"]
                ),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    async def save_reviews(self, learner_id: str, items: dict[str, ReviewItem]) -> None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM review_items WHERE learner_id=$1", learner_id
                )
                if items:
                    await conn.executemany(
                        """
                        INSERT INTO review_items
                            (learner_id, knowledge_id, easiness_factor, interval_days,
                             repetition, next_review, last_review, total_reviews)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                        """,
                        [
                            (
                                learner_id,
                                item.knowledge_id,
                                item.easiness_factor,
                                item.interval_days,
                                item.repetition,
                                _utc(item.next_review),
                                _utc(item.last_review),
                                item.total_reviews,
                            )
                            for item in items.values()
                        ],
                    )

    async def load_reviews(self, learner_id: str) -> dict[str, ReviewItem]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM review_items WHERE learner_id=$1", learner_id
            )
        result: dict[str, ReviewItem] = {}
        for row in rows:
            result[row["knowledge_id"]] = ReviewItem(
                knowledge_id=row["knowledge_id"],
                easiness_factor=row["easiness_factor"],
                interval_days=row["interval_days"],
                repetition=row["repetition"],
                next_review=ensure_utc(row["next_review"]) or utcnow(),
                last_review=ensure_utc(row["last_review"]),
                total_reviews=row["total_reviews"],
            )
        return result

    # ── 题库与答题记录 ──
    async def seed_questions(self, questions: list[Question]) -> int:
        """只写内容有变化的题；返回实际写入条数。"""
        if not questions:
            return 0
        async with self.pool.acquire() as conn:
            existing_rows = await conn.fetch(
                """
                SELECT id, knowledge_id, grade, type, stem, options::text AS options,
                       answer, accepted::text AS accepted, explanation, difficulty,
                       source, version
                FROM questions
                WHERE id = ANY($1::text[])
                """,
                [question.id for question in questions],
            )
            existing = {
                row["id"]: self._question_signature_from_row(row) for row in existing_rows
            }
            changed = [
                question
                for question in questions
                if existing.get(question.id) != _question_signature(question)
            ]
            if not changed:
                return 0
            rows = [
                (
                    question.id,
                    question.knowledge_id,
                    question.grade,
                    question.type.value,
                    question.stem,
                    json.dumps(question.options, ensure_ascii=False),
                    question.answer,
                    json.dumps(question.accepted, ensure_ascii=False),
                    question.explanation,
                    question.difficulty,
                    question.source,
                    question.version,
                )
                for question in changed
            ]
            async with conn.transaction():
                await conn.executemany(
                    """
                    INSERT INTO questions
                        (id, knowledge_id, grade, type, stem, options, answer,
                         accepted, explanation, difficulty, source, version)
                    VALUES($1,$2,$3,$4,$5,$6::jsonb,$7,$8::jsonb,$9,$10,$11,$12)
                    ON CONFLICT (id) DO UPDATE SET
                        knowledge_id=excluded.knowledge_id,
                        grade=excluded.grade,
                        type=excluded.type,
                        stem=excluded.stem,
                        options=excluded.options,
                        answer=excluded.answer,
                        accepted=excluded.accepted,
                        explanation=excluded.explanation,
                        difficulty=excluded.difficulty,
                        source=excluded.source,
                        version=excluded.version
                    """,
                    rows,
                )
        return len(rows)

    @staticmethod
    def _question_signature_from_row(row: Any) -> tuple:
        def _as_json(value: Any) -> str:
            return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

        options = row["options"]
        accepted = row["accepted"]
        return (
            row["knowledge_id"],
            row["grade"],
            row["type"],
            row["stem"],
            _as_json(json.loads(options) if isinstance(options, str) else options),
            row["answer"],
            _as_json(json.loads(accepted) if isinstance(accepted, str) else accepted),
            row["explanation"],
            row["difficulty"],
            row["source"],
            row["version"],
        )

    @staticmethod
    def _question_from_row(row: Any) -> Question:
        options = row["options"]
        accepted = row["accepted"]
        if isinstance(options, str):
            options = json.loads(options)
        if isinstance(accepted, str):
            accepted = json.loads(accepted)
        return Question(
            id=row["id"],
            knowledge_id=row["knowledge_id"],
            grade=row["grade"],
            type=QuestionType(row["type"]),
            stem=row["stem"],
            options=list(options or []),
            answer=row["answer"],
            accepted=list(accepted or []),
            explanation=row["explanation"],
            difficulty=row["difficulty"],
            source=row["source"],
            version=row["version"],
        )

    async def get_question(self, question_id: str) -> Question | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM questions WHERE id=$1", question_id
            )
        return self._question_from_row(row) if row else None

    async def list_questions(
        self,
        knowledge_id: str | None = None,
        grade: int | None = None,
        limit: int = 100,
    ) -> list[Question]:
        clauses: list[str] = []
        params: list[Any] = []
        if knowledge_id:
            params.append(knowledge_id)
            clauses.append(f"knowledge_id=${len(params)}")
        if grade is not None:
            params.append(grade)
            clauses.append(f"grade=${len(params)}")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM questions {where} "
                f"ORDER BY grade, difficulty, id LIMIT ${len(params)}",
                *params,
            )
        return [self._question_from_row(row) for row in rows]

    async def save_attempt(self, attempt: Attempt) -> bool:
        """写入成功返回 True；幂等键冲突返回 False。"""
        async with self.pool.acquire() as conn:
            status = await conn.execute(
                """
                INSERT INTO attempts
                    (id, learner_id, question_id, knowledge_id, answer,
                     is_correct, time_spent_seconds, created_at,
                     idempotency_key, request_fingerprint)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                ON CONFLICT DO NOTHING
                """,
                attempt.id,
                attempt.learner_id,
                attempt.question_id,
                attempt.knowledge_id,
                attempt.answer,
                attempt.is_correct,
                attempt.time_spent_seconds,
                _utc(attempt.created_at),
                attempt.idempotency_key,
                attempt.request_fingerprint,
            )
        return status == "INSERT 0 1"

    @staticmethod
    def _attempt_from_row(row: Any) -> Attempt:
        return Attempt(
            id=row["id"],
            learner_id=row["learner_id"],
            question_id=row["question_id"],
            knowledge_id=row["knowledge_id"],
            answer=row["answer"],
            is_correct=bool(row["is_correct"]),
            time_spent_seconds=row["time_spent_seconds"],
            created_at=row["created_at"],
            idempotency_key=row["idempotency_key"],
            request_fingerprint=row["request_fingerprint"],
        )

    async def get_attempt_by_idempotency(
        self, learner_id: str, idempotency_key: str
    ) -> Attempt | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM attempts WHERE learner_id=$1 AND idempotency_key=$2",
                learner_id,
                idempotency_key,
            )
        return self._attempt_from_row(row) if row else None

    async def count_question_attempts(self, learner_id: str, question_id: str) -> int:
        """这道题此前被该学生提交过几次；用于判断是否首次作答。"""
        async with self.pool.acquire() as conn:
            return int(
                await conn.fetchval(
                    "SELECT COUNT(*) FROM attempts WHERE learner_id=$1 AND question_id=$2",
                    learner_id,
                    question_id,
                )
                or 0
            )

    async def list_attempts(self, learner_id: str, limit: int = 50) -> list[Attempt]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM attempts
                WHERE learner_id=$1
                ORDER BY created_at DESC, id DESC
                LIMIT $2
                """,
                learner_id,
                max(1, min(limit, 500)),
            )
        return [self._attempt_from_row(row) for row in rows]

    # ── 事件 ──
    async def append_event(self, event: Event) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO events
                    (id, type, source, learner_id, correlation_id, timestamp, data)
                VALUES($1,$2,$3,$4,$5,$6,$7::jsonb)
                ON CONFLICT (id) DO NOTHING
                """,
                event.id,
                event.type.value,
                event.source,
                event.learner_id,
                event.correlation_id,
                _utc(event.timestamp),
                json.dumps(event.data, ensure_ascii=False, default=str),
            )

    async def count_events(self) -> int:
        async with self.pool.acquire() as conn:
            return int(await conn.fetchval("SELECT COUNT(*) FROM events") or 0)

    async def get_events(self, learner_id: str, limit: int = 50) -> list[Event]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM events
                WHERE learner_id=$1
                ORDER BY timestamp DESC, id DESC
                LIMIT $2
                """,
                learner_id,
                max(1, limit),
            )
        events: list[Event] = []
        for row in reversed(rows):
            data = row["data"]
            if isinstance(data, str):
                data = json.loads(data)
            events.append(
                Event(
                    id=row["id"],
                    type=EventType(row["type"]),
                    source=row["source"],
                    learner_id=row["learner_id"],
                    correlation_id=row["correlation_id"],
                    timestamp=row["timestamp"],
                    data=data,
                )
            )
        return events
