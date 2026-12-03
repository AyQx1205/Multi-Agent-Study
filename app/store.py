"""SQLite 持久化 —— 落库、事件记录与提交事务。

对应教程：04-进阶/14-持久化与并发一致性.md

设计要点：
- knowledge_states 的 version 列是**行修订号**（每次写入 +1），用于观测和排查；
  并发控制不靠它——单进程用 learner 级 asyncio 锁，多实例用 PostgreSQL 的
  `pg_advisory_xact_lock`，SQLite 开发模式用 `BEGIN IMMEDIATE`；
- events 是 append-only，主键去重。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.core.accounts import AuditLogEntry, Classroom, Organization, Role, SessionRecord, User
from app.core.content import Attempt, Question, QuestionType
from app.core.errors import BootstrapAlreadyCompletedError, IdempotencyConflictError
from app.core.events import Event, EventType
from app.core.jobs import (
    DEAD,
    DONE,
    PENDING,
    RUNNING,
    JobRecord,
)
from app.core.learner_model import KnowledgeState, LearnerModel
from app.core.reviews import ReviewTask
from app.core.spaced_repetition import ReviewItem
from app.core.timeutil import ensure_utc, parse_iso_utc, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS learners (
    learner_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    metadata   TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS knowledge_states (
    learner_id    TEXT NOT NULL,
    knowledge_id  TEXT NOT NULL,
    mastery       REAL NOT NULL,
    alpha         REAL NOT NULL DEFAULT 1,
    beta          REAL NOT NULL DEFAULT 9,
    attempts      INTEGER NOT NULL DEFAULT 0,
    correct_count INTEGER NOT NULL DEFAULT 0,
    streak        INTEGER NOT NULL DEFAULT 0,
    last_attempt  TEXT,
    version       INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (learner_id, knowledge_id)
);

CREATE TABLE IF NOT EXISTS review_items (
    learner_id      TEXT NOT NULL,
    knowledge_id    TEXT NOT NULL,
    easiness_factor REAL NOT NULL DEFAULT 2.5,
    interval_days   REAL NOT NULL DEFAULT 0,
    repetition      INTEGER NOT NULL DEFAULT 0,
    next_review     TEXT NOT NULL,
    last_review     TEXT,
    total_reviews   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (learner_id, knowledge_id)
);

CREATE TABLE IF NOT EXISTS events (
    id             TEXT PRIMARY KEY,
    type           TEXT NOT NULL,
    source         TEXT NOT NULL,
    learner_id     TEXT NOT NULL,
    correlation_id TEXT,
    timestamp      TEXT NOT NULL,
    data           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_learner ON events(learner_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_events_corr ON events(correlation_id);

CREATE TABLE IF NOT EXISTS questions (
    id           TEXT PRIMARY KEY,
    knowledge_id TEXT NOT NULL,
    grade        INTEGER NOT NULL,
    type         TEXT NOT NULL,
    stem         TEXT NOT NULL,
    options      TEXT NOT NULL DEFAULT '[]',
    answer       TEXT NOT NULL,
    accepted     TEXT NOT NULL DEFAULT '[]',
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
    is_correct         INTEGER NOT NULL,
    time_spent_seconds REAL NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL,
    idempotency_key    TEXT,
    request_fingerprint TEXT
);
CREATE INDEX IF NOT EXISTS idx_attempts_learner ON attempts(learner_id, created_at);
CREATE INDEX IF NOT EXISTS idx_attempts_question ON attempts(question_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_attempts_idem
    ON attempts(learner_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS organizations (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    slug       TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    org_id        TEXT NOT NULL,
    email         TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    display_name  TEXT NOT NULL,
    role          TEXT NOT NULL,
    is_active     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    UNIQUE (org_id, email)
);
CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);

CREATE TABLE IF NOT EXISTS classes (
    id         TEXT PRIMARY KEY,
    org_id     TEXT NOT NULL,
    name       TEXT NOT NULL,
    code       TEXT NOT NULL,
    teacher_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (org_id, code)
);

CREATE TABLE IF NOT EXISTS enrollments (
    class_id   TEXT NOT NULL,
    user_id    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (class_id, user_id)
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON auth_sessions(user_id);

CREATE TABLE IF NOT EXISTS ws_tickets (
    ticket_hash TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    used_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_ws_tickets_user ON ws_tickets(user_id);

CREATE TABLE IF NOT EXISTS login_throttle (
    throttle_key TEXT PRIMARY KEY,
    failures     INTEGER NOT NULL DEFAULT 0,
    window_start TEXT NOT NULL,
    locked_until TEXT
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
    metadata      TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_org_created ON audit_logs(org_id, created_at);

CREATE TABLE IF NOT EXISTS jobs (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    payload      TEXT NOT NULL DEFAULT '{}',
    status       TEXT NOT NULL DEFAULT 'pending',
    attempts     INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    run_after    TEXT NOT NULL,
    locked_at    TEXT,
    error        TEXT,
    dedupe_key   TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(status, run_after);
CREATE UNIQUE INDEX IF NOT EXISTS uq_jobs_dedupe
    ON jobs(dedupe_key) WHERE dedupe_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS agent_states (
    learner_id    TEXT NOT NULL,
    agent         TEXT NOT NULL,
    payload       TEXT NOT NULL DEFAULT '{}',
    last_event_at TEXT,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (learner_id, agent)
);

CREATE TABLE IF NOT EXISTS conversations (
    id             TEXT PRIMARY KEY,
    learner_id     TEXT NOT NULL,
    role           TEXT NOT NULL,
    content        TEXT NOT NULL,
    correlation_id TEXT,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversations_learner
    ON conversations(learner_id, created_at);

CREATE TABLE IF NOT EXISTS review_tasks (
    id            TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL,
    learner_id    TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'tutor_answer',
    status        TEXT NOT NULL DEFAULT 'pending',
    payload       TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    decided_at    TEXT,
    decided_by    TEXT,
    decision      TEXT,
    final_content TEXT
);
CREATE INDEX IF NOT EXISTS idx_review_status ON review_tasks(status, created_at);
CREATE INDEX IF NOT EXISTS idx_review_learner ON review_tasks(learner_id, created_at);
"""


def _question_signature(question: Question) -> tuple:
    """题目的内容指纹：只有这些字段变了才需要重写题库。"""
    return (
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


class SqliteStore:
    def __init__(
        self, path: str | Path = "knowledge.db", *, apply_schema: bool = True
    ) -> None:
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        if apply_schema:
            self.conn.executescript(SCHEMA)
            self._ensure_columns()
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.commit()

    def _ensure_columns(self) -> None:
        """兼容已有 attempts 表：旧库没有幂等列。"""
        columns = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(attempts)").fetchall()
        }
        if "idempotency_key" not in columns:
            self.conn.execute("ALTER TABLE attempts ADD COLUMN idempotency_key TEXT")
        if "request_fingerprint" not in columns:
            self.conn.execute("ALTER TABLE attempts ADD COLUMN request_fingerprint TEXT")
        self.conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_attempts_idem
            ON attempts(learner_id, idempotency_key)
            WHERE idempotency_key IS NOT NULL
            """
        )

    def close(self) -> None:
        self.conn.close()

    def healthcheck(self) -> bool:
        required = ("attempts", "ws_tickets", "login_throttle", "audit_logs")
        try:
            placeholders = ",".join("?" for _ in required)
            row = self.conn.execute(
                f"""
                SELECT COUNT(*) FROM sqlite_master
                WHERE type='table' AND name IN ({placeholders})
                """,
                required,
            ).fetchone()
            return bool(row and row[0] == len(required))
        except Exception:
            return False

    # ── 组织 / 用户 / 班级 / 会话 ──
    @staticmethod
    def _organization_from_row(row: sqlite3.Row) -> Organization:
        return Organization(
            id=row["id"],
            name=row["name"],
            slug=row["slug"],
            created_at=parse_iso_utc(row["created_at"]),
        )

    @staticmethod
    def _user_from_row(row: sqlite3.Row) -> User:
        return User(
            id=row["id"],
            org_id=row["org_id"],
            email=row["email"],
            display_name=row["display_name"],
            role=Role(row["role"]),
            is_active=bool(row["is_active"]),
            created_at=parse_iso_utc(row["created_at"]),
        )

    @staticmethod
    def _class_from_row(row: sqlite3.Row) -> Classroom:
        return Classroom(
            id=row["id"],
            org_id=row["org_id"],
            name=row["name"],
            code=row["code"],
            teacher_id=row["teacher_id"],
            created_at=parse_iso_utc(row["created_at"]),
        )

    def count_users(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"])

    def create_organization(self, name: str, slug: str) -> Organization:
        org = Organization(
            id=str(uuid.uuid4()),
            name=name,
            slug=slug,
            created_at=utcnow(),
        )
        try:
            self.conn.execute(
                "INSERT INTO organizations(id, name, slug, created_at) VALUES (?,?,?,?)",
                (org.id, org.name, org.slug, org.created_at.isoformat()),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("organization slug already exists") from exc
        self.conn.commit()
        return org

    def get_organization(self, org_id: str) -> Organization | None:
        row = self.conn.execute(
            "SELECT * FROM organizations WHERE id=?", (org_id,)
        ).fetchone()
        return self._organization_from_row(row) if row else None

    def get_organization_by_slug(self, slug: str) -> Organization | None:
        row = self.conn.execute(
            "SELECT * FROM organizations WHERE slug=?", (slug,)
        ).fetchone()
        return self._organization_from_row(row) if row else None

    def create_user(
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
            created_at=utcnow(),
        )
        try:
            self.conn.execute(
                """
                INSERT INTO users
                    (id, org_id, email, password_hash, display_name, role, is_active, created_at)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    user.id,
                    user.org_id,
                    user.email,
                    password_hash,
                    user.display_name,
                    user.role.value,
                    int(user.is_active),
                    user.created_at.isoformat(),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("user already exists in this organization") from exc
        self.conn.commit()
        return user

    def create_organization_with_admin(
        self,
        name: str,
        slug: str,
        email: str,
        password_hash: str,
        display_name: str,
        *,
        require_no_users: bool = False,
    ) -> tuple[Organization, User]:
        """在同一个写事务里创建组织 + 首个管理员。

        `require_no_users=True` 用于 `/auth/bootstrap`：先 `COUNT(*)` 再插入，
        检查和写入必须在同一事务里，否则两个并发请求会各自建出一套组织/管理员。
        """
        if self.conn.in_transaction:
            self.conn.rollback()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if require_no_users:
                count = self.conn.execute(
                    "SELECT COUNT(*) AS n FROM users"
                ).fetchone()["n"]
                if count > 0:
                    raise BootstrapAlreadyCompletedError("bootstrap already completed")

            org = Organization(
                id=str(uuid.uuid4()), name=name, slug=slug, created_at=utcnow()
            )
            user = User(
                id=str(uuid.uuid4()),
                org_id=org.id,
                email=email.lower().strip(),
                display_name=display_name,
                role=Role.ADMIN,
                created_at=utcnow(),
            )
            self.conn.execute(
                "INSERT INTO organizations(id, name, slug, created_at) VALUES (?,?,?,?)",
                (org.id, org.name, org.slug, org.created_at.isoformat()),
            )
            self.conn.execute(
                """
                INSERT INTO users
                    (id, org_id, email, password_hash, display_name, role,
                     is_active, created_at)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    user.id,
                    user.org_id,
                    user.email,
                    password_hash,
                    user.display_name,
                    user.role.value,
                    int(user.is_active),
                    user.created_at.isoformat(),
                ),
            )
            self.conn.commit()
            return org, user
        except sqlite3.IntegrityError as exc:
            self.conn.rollback()
            raise ValueError("organization or admin already exists") from exc
        except BaseException:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def get_user_by_id(self, user_id: str) -> User | None:
        row = self.conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return self._user_from_row(row) if row else None

    def get_user_by_email(self, org_id: str, email: str) -> User | None:
        row = self.conn.execute(
            "SELECT * FROM users WHERE org_id=? AND email=?",
            (org_id, email.lower().strip()),
        ).fetchone()
        return self._user_from_row(row) if row else None

    def get_user_credentials(self, org_id: str, email: str) -> tuple[User, str] | None:
        row = self.conn.execute(
            "SELECT * FROM users WHERE org_id=? AND email=?",
            (org_id, email.lower().strip()),
        ).fetchone()
        if row is None:
            return None
        return self._user_from_row(row), row["password_hash"]

    def list_users(self, org_id: str) -> list[User]:
        rows = self.conn.execute(
            "SELECT * FROM users WHERE org_id=? ORDER BY created_at, id", (org_id,)
        ).fetchall()
        return [self._user_from_row(row) for row in rows]

    def create_class(
        self, org_id: str, name: str, code: str, teacher_id: str | None = None
    ) -> Classroom:
        classroom = Classroom(
            id=str(uuid.uuid4()),
            org_id=org_id,
            name=name,
            code=code.strip().upper(),
            teacher_id=teacher_id,
            created_at=utcnow(),
        )
        try:
            self.conn.execute(
                """
                INSERT INTO classes(id, org_id, name, code, teacher_id, created_at)
                VALUES (?,?,?,?,?,?)
                """,
                (
                    classroom.id,
                    classroom.org_id,
                    classroom.name,
                    classroom.code,
                    classroom.teacher_id,
                    classroom.created_at.isoformat(),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("class code already exists in this organization") from exc
        self.conn.commit()
        return classroom

    def get_class(self, class_id: str) -> Classroom | None:
        row = self.conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()
        return self._class_from_row(row) if row else None

    def get_class_by_code(self, org_id: str, code: str) -> Classroom | None:
        row = self.conn.execute(
            "SELECT * FROM classes WHERE org_id=? AND code=?",
            (org_id, code.strip().upper()),
        ).fetchone()
        return self._class_from_row(row) if row else None

    def list_classes_for_user(self, user: User) -> list[Classroom]:
        if user.role is Role.ADMIN:
            rows = self.conn.execute(
                "SELECT * FROM classes WHERE org_id=? ORDER BY created_at, id",
                (user.org_id,),
            ).fetchall()
        elif user.role is Role.TEACHER:
            rows = self.conn.execute(
                "SELECT * FROM classes WHERE org_id=? AND teacher_id=? "
                "ORDER BY created_at, id",
                (user.org_id, user.id),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT c.* FROM classes c
                JOIN enrollments e ON e.class_id=c.id
                WHERE c.org_id=? AND e.user_id=?
                ORDER BY c.created_at, c.id
                """,
                (user.org_id, user.id),
            ).fetchall()
        return [self._class_from_row(row) for row in rows]

    def add_enrollment(self, class_id: str, user_id: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO enrollments(class_id, user_id, created_at) VALUES (?,?,?)",
            (class_id, user_id, utcnow().isoformat()),
        )
        self.conn.commit()

    def list_class_students(self, class_id: str) -> list[User]:
        rows = self.conn.execute(
            """
            SELECT u.* FROM users u
            JOIN enrollments e ON e.user_id=u.id
            WHERE e.class_id=?
            ORDER BY u.display_name, u.id
            """,
            (class_id,),
        ).fetchall()
        return [self._user_from_row(row) for row in rows]

    def user_in_org(self, user_id: str, org_id: str) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM users WHERE id=? AND org_id=?", (user_id, org_id)
            ).fetchone()
            is not None
        )

    def is_teacher_of_student(self, teacher_id: str, student_id: str) -> bool:
        row = self.conn.execute(
            """
            SELECT 1 FROM classes c
            JOIN enrollments e ON e.class_id=c.id
            WHERE c.teacher_id=? AND e.user_id=?
            """,
            (teacher_id, student_id),
        ).fetchone()
        return row is not None

    # ── 会话 ──
    def create_session(
        self, token_hash: str, user_id: str, created_at: datetime, expires_at: datetime
    ) -> SessionRecord:
        self.conn.execute(
            """
            INSERT INTO auth_sessions(token_hash, user_id, created_at, expires_at)
            VALUES (?,?,?,?)
            """,
            (token_hash, user_id, created_at.isoformat(), expires_at.isoformat()),
        )
        self.conn.commit()
        return SessionRecord(
            token_hash=token_hash,
            user_id=user_id,
            created_at=created_at,
            expires_at=expires_at,
        )

    def get_session(self, token_hash: str) -> SessionRecord | None:
        row = self.conn.execute(
            "SELECT * FROM auth_sessions WHERE token_hash=?", (token_hash,)
        ).fetchone()
        if row is None:
            return None
        return SessionRecord(
            token_hash=row["token_hash"],
            user_id=row["user_id"],
            created_at=parse_iso_utc(row["created_at"]),
            expires_at=parse_iso_utc(row["expires_at"]),
            revoked_at=parse_iso_utc(row["revoked_at"]),
        )

    def revoke_session(self, token_hash: str) -> None:
        self.conn.execute(
            "UPDATE auth_sessions SET revoked_at=? WHERE token_hash=?",
            (utcnow().isoformat(), token_hash),
        )
        self.conn.commit()

    def has_active_session(self, user_id: str, now: datetime) -> bool:
        """该用户是否还有未撤销、未过期、且账号仍启用的会话。

        WebSocket 每条消息前用它复查：会话被撤销（登出）或过期后，
        已建立的连接不能再提交任何东西。
        """
        rows = self.conn.execute(
            """
            SELECT s.expires_at FROM auth_sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.user_id=? AND s.revoked_at IS NULL AND u.is_active=1
            """,
            (user_id,),
        ).fetchall()
        current = ensure_utc(now) or utcnow()
        for row in rows:
            expires_at = parse_iso_utc(row["expires_at"])
            if expires_at is not None and expires_at > current:
                return True
        return False

    # ── 过期数据清理 ──
    def purge_expired(
        self, now: datetime, throttle_before: datetime
    ) -> dict[str, int]:
        """删除过期/已撤销的会话、已用/过期的 WS ticket、失效的登录限流记录。

        只删「确定已经没用」的行：学习记录（events/attempts）不在这里处理，
        它们由 `purge_history` 按留存策略单独清理。
        """
        current = ensure_utc(now) or utcnow()
        stale = ensure_utc(throttle_before) or current
        now_iso = current.isoformat()
        stale_iso = stale.isoformat()
        counts: dict[str, int] = {}
        with self.conn:
            cursor = self.conn.execute(
                """
                DELETE FROM auth_sessions
                WHERE datetime(expires_at) <= datetime(?)
                   OR (revoked_at IS NOT NULL AND datetime(revoked_at) <= datetime(?))
                """,
                (now_iso, now_iso),
            )
            counts["auth_sessions"] = cursor.rowcount
            cursor = self.conn.execute(
                """
                DELETE FROM ws_tickets
                WHERE used_at IS NOT NULL OR datetime(expires_at) <= datetime(?)
                """,
                (now_iso,),
            )
            counts["ws_tickets"] = cursor.rowcount
            cursor = self.conn.execute(
                """
                DELETE FROM login_throttle
                WHERE datetime(window_start) <= datetime(?)
                  AND (locked_until IS NULL OR datetime(locked_until) <= datetime(?))
                """,
                (stale_iso, now_iso),
            )
            counts["login_throttle"] = cursor.rowcount
        return counts

    def purge_history(self, before: datetime) -> dict[str, int]:
        """按留存策略删除历史事件与答题记录（默认不启用）。"""
        cutoff = ensure_utc(before) or utcnow()
        cutoff_iso = cutoff.isoformat()
        counts: dict[str, int] = {}
        with self.conn:
            cursor = self.conn.execute(
                "DELETE FROM events WHERE datetime(timestamp) < datetime(?)",
                (cutoff_iso,),
            )
            counts["events"] = cursor.rowcount
            cursor = self.conn.execute(
                "DELETE FROM attempts WHERE datetime(created_at) < datetime(?)",
                (cutoff_iso,),
            )
            counts["attempts"] = cursor.rowcount
        return counts

    # ── 后台任务（outbox + worker） ──
    @staticmethod
    def _job_from_row(row: sqlite3.Row) -> JobRecord:
        return JobRecord(
            id=row["id"],
            kind=row["kind"],
            payload=json.loads(row["payload"] or "{}"),
            status=row["status"],
            attempts=row["attempts"],
            max_attempts=row["max_attempts"],
            run_after=parse_iso_utc(row["run_after"]) or utcnow(),
            locked_at=parse_iso_utc(row["locked_at"]),
            error=row["error"],
            dedupe_key=row["dedupe_key"],
            created_at=parse_iso_utc(row["created_at"]) or utcnow(),
            updated_at=parse_iso_utc(row["updated_at"]) or utcnow(),
        )

    def _insert_jobs_no_commit(self, jobs: list[JobRecord]) -> int:
        created = 0
        for job in jobs:
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO jobs
                    (id, kind, payload, status, attempts, max_attempts,
                     run_after, locked_at, error, dedupe_key, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    job.id,
                    job.kind,
                    json.dumps(job.payload, ensure_ascii=False, default=str),
                    job.status,
                    job.attempts,
                    job.max_attempts,
                    job.run_after.isoformat(),
                    job.locked_at.isoformat() if job.locked_at else None,
                    job.error,
                    job.dedupe_key,
                    job.created_at.isoformat(),
                    job.updated_at.isoformat(),
                ),
            )
            created += max(0, cursor.rowcount)
        return created

    def enqueue_jobs(self, jobs: list[JobRecord]) -> int:
        if not jobs:
            return 0
        with self.conn:
            return self._insert_jobs_no_commit(jobs)

    def claim_jobs(
        self,
        limit: int,
        now: datetime,
        stale_after_seconds: int = 600,
    ) -> list[JobRecord]:
        """抢占可执行任务：到期的 pending，以及 worker 崩溃后卡住的 running。

        `attempts` 在抢占时 +1，所以重试次数以「被抢占过几次」计。
        """
        current = ensure_utc(now) or utcnow()
        now_iso = current.isoformat()
        stale_iso = (current - timedelta(seconds=stale_after_seconds)).isoformat()
        with self.conn:
            # 卡在 running 且已经用尽重试的，直接进死信，避免永远占着
            self.conn.execute(
                """
                UPDATE jobs
                SET status=?, error=COALESCE(error, 'stale worker: exceeded max attempts'),
                    updated_at=?
                WHERE status=? AND attempts >= max_attempts
                  AND locked_at IS NOT NULL AND datetime(locked_at) <= datetime(?)
                """,
                (DEAD, now_iso, RUNNING, stale_iso),
            )
            rows = self.conn.execute(
                """
                SELECT * FROM jobs
                WHERE attempts < max_attempts
                  AND (
                        (status=? AND datetime(run_after) <= datetime(?))
                     OR (status=? AND locked_at IS NOT NULL AND datetime(locked_at) <= datetime(?))
                  )
                ORDER BY datetime(run_after)
                LIMIT ?
                """,
                (PENDING, now_iso, RUNNING, stale_iso, max(1, limit)),
            ).fetchall()
            if not rows:
                return []
            self.conn.executemany(
                """
                UPDATE jobs
                SET status=?, attempts=attempts+1, locked_at=?, updated_at=?
                WHERE id=?
                """,
                [(RUNNING, now_iso, now_iso, row["id"]) for row in rows],
            )
            claimed = []
            for row in rows:
                record = self._job_from_row(row)
                record.status = RUNNING
                record.attempts = row["attempts"] + 1
                record.locked_at = current
                record.updated_at = current
                claimed.append(record)
            return claimed

    def finish_job(self, job_id: str, status: str, error: str | None = None) -> None:
        now_iso = utcnow().isoformat()
        with self.conn:
            self.conn.execute(
                "UPDATE jobs SET status=?, locked_at=NULL, error=?, updated_at=? WHERE id=?",
                (status, error, now_iso, job_id),
            )

    def reschedule_job(
        self, job_id: str, run_after: datetime, error: str | None = None
    ) -> None:
        now_iso = utcnow().isoformat()
        with self.conn:
            self.conn.execute(
                """
                UPDATE jobs
                SET status=?, locked_at=NULL, run_after=?, error=?, updated_at=?
                WHERE id=?
                """,
                (
                    PENDING,
                    (ensure_utc(run_after) or utcnow()).isoformat(),
                    error,
                    now_iso,
                    job_id,
                ),
            )

    def job_stats(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
        ).fetchall()
        stats = {row["status"]: int(row["n"]) for row in rows}
        for status in (PENDING, RUNNING, DONE, DEAD):
            stats.setdefault(status, 0)
        return stats

    def list_due_review_learners(
        self, now: datetime, limit: int = 50
    ) -> list[str]:
        """哪些学习者有到期的复习项（用于后台推送提醒）。"""
        current = ensure_utc(now) or utcnow()
        rows = self.conn.execute(
            """
            SELECT DISTINCT learner_id FROM review_items
            WHERE datetime(next_review) <= datetime(?)
            LIMIT ?
            """,
            (current.isoformat(), max(1, limit)),
        ).fetchall()
        return [row["learner_id"] for row in rows]

    # ── Agent 状态快照 ──
    def _save_agent_states_no_commit(
        self,
        learner_id: str,
        states: dict[str, dict],
        last_event_at: datetime | None = None,
    ) -> None:
        now = utcnow().isoformat()
        event_at = (ensure_utc(last_event_at) or utcnow()).isoformat()
        for agent, payload in states.items():
            self.conn.execute(
                """
                INSERT INTO agent_states
                    (learner_id, agent, payload, last_event_at, updated_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT(learner_id, agent) DO UPDATE SET
                    payload=excluded.payload,
                    last_event_at=excluded.last_event_at,
                    updated_at=excluded.updated_at
                """,
                (
                    learner_id,
                    agent,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    event_at,
                    now,
                ),
            )

    def save_agent_states(
        self,
        learner_id: str,
        states: dict[str, dict],
        last_event_at: datetime | None = None,
    ) -> None:
        if not states:
            return
        with self.conn:
            self._save_agent_states_no_commit(learner_id, states, last_event_at)

    def load_agent_states(self, learner_id: str) -> dict[str, dict]:
        rows = self.conn.execute(
            "SELECT agent, payload FROM agent_states WHERE learner_id=?", (learner_id,)
        ).fetchall()
        return {row["agent"]: json.loads(row["payload"] or "{}") for row in rows}

    # ── 对话历史 ──
    def append_conversation(
        self,
        learner_id: str,
        role: str,
        content: str,
        correlation_id: str | None = None,
        created_at: datetime | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO conversations
                    (id, learner_id, role, content, correlation_id, created_at)
                VALUES (?,?,?,?,?,?)
                """,
                (
                    uuid.uuid4().hex,
                    learner_id,
                    role,
                    content,
                    correlation_id,
                    (ensure_utc(created_at) or utcnow()).isoformat(),
                ),
            )

    def list_conversations(self, learner_id: str, limit: int = 20) -> list[dict]:
        rows = self.conn.execute(
            """
            SELECT role, content, correlation_id, created_at
            FROM conversations
            WHERE learner_id=?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (learner_id, max(1, min(limit, 200))),
        ).fetchall()
        return [
            {
                "role": row["role"],
                "content": row["content"],
                "correlation_id": row["correlation_id"],
                "created_at": row["created_at"],
            }
            for row in reversed(rows)
        ]

    # ── 人在环：复核任务 ──
    @staticmethod
    def _review_from_row(row: sqlite3.Row) -> ReviewTask:
        return ReviewTask(
            id=row["id"],
            run_id=row["run_id"],
            learner_id=row["learner_id"],
            kind=row["kind"],
            status=row["status"],
            payload=json.loads(row["payload"] or "{}"),
            created_at=parse_iso_utc(row["created_at"]) or utcnow(),
            decided_at=parse_iso_utc(row["decided_at"]),
            decided_by=row["decided_by"],
            decision=row["decision"],
            final_content=row["final_content"],
        )

    def create_review_task(self, task: ReviewTask) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO review_tasks
                    (id, run_id, learner_id, kind, status, payload, created_at,
                     decided_at, decided_by, decision, final_content)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    task.id,
                    task.run_id,
                    task.learner_id,
                    task.kind,
                    task.status,
                    json.dumps(task.payload, ensure_ascii=False, default=str),
                    task.created_at.isoformat(),
                    task.decided_at.isoformat() if task.decided_at else None,
                    task.decided_by,
                    task.decision,
                    task.final_content,
                ),
            )

    def get_review_task(self, task_id: str) -> ReviewTask | None:
        row = self.conn.execute(
            "SELECT * FROM review_tasks WHERE id=?", (task_id,)
        ).fetchone()
        return self._review_from_row(row) if row else None

    def list_review_tasks(
        self,
        status: str | None = "pending",
        limit: int = 50,
        learner_ids: list[str] | None = None,
    ) -> list[ReviewTask]:
        clauses: list[str] = []
        params: list[object] = []
        if status:
            clauses.append("status=?")
            params.append(status)
        if learner_ids is not None:
            if not learner_ids:
                return []
            clauses.append(f"learner_id IN ({','.join('?' for _ in learner_ids)})")
            params.extend(learner_ids)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        rows = self.conn.execute(
            f"SELECT * FROM review_tasks {where} ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
        return [self._review_from_row(row) for row in rows]

    def decide_review_task(
        self,
        task_id: str,
        *,
        status: str,
        decision: str,
        final_content: str | None,
        decided_by: str | None,
    ) -> bool:
        """只有 pending 的任务能被决策；返回是否成功（幂等：重复决策返回 False）。"""
        with self.conn:
            cursor = self.conn.execute(
                """
                UPDATE review_tasks
                SET status=?, decision=?, final_content=?, decided_by=?, decided_at=?
                WHERE id=? AND status='pending'
                """,
                (
                    status,
                    decision,
                    final_content,
                    decided_by,
                    utcnow().isoformat(),
                    task_id,
                ),
            )
        return cursor.rowcount == 1

    def count_review_tasks(self, status: str = "pending") -> int:
        return int(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM review_tasks WHERE status=?", (status,)
            ).fetchone()["n"]
        )

    def purge_jobs(self, before: datetime) -> int:
        """只删已经结束（done/dead）且足够老的任务，pending/running 一律不动。"""
        cutoff = (ensure_utc(before) or utcnow()).isoformat()
        with self.conn:
            cursor = self.conn.execute(
                """
                DELETE FROM jobs
                WHERE status IN ('done', 'dead') AND datetime(updated_at) < datetime(?)
                """,
                (cutoff,),
            )
        return cursor.rowcount

    def review_stats(self) -> dict[str, Any]:
        """复核运行情况：各状态计数、决策分布、人工处理时延、拦截率。"""
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM review_tasks GROUP BY status"
        ).fetchall()
        by_status = {row["status"]: int(row["n"]) for row in rows}
        total = sum(by_status.values())

        decided_rows = self.conn.execute(
            "SELECT created_at, decided_at FROM review_tasks WHERE decided_at IS NOT NULL"
        ).fetchall()
        latencies: list[float] = []
        for row in decided_rows:
            created = parse_iso_utc(row["created_at"])
            decided_at = parse_iso_utc(row["decided_at"])
            if created and decided_at:
                latencies.append(max(0.0, (decided_at - created).total_seconds()))
        latencies.sort()

        decided = len(latencies) or sum(
            by_status.get(status, 0)
            for status in ("approved", "edited", "rejected", "timeout")
        )
        student_turns = int(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM conversations WHERE role='student'"
            ).fetchone()["n"]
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
            # 需要人工介入的比例：复核任务数 / 学生提问数
            "intercept_rate": round(total / student_turns, 4) if student_turns else 0.0,
            "avg_decision_seconds": (
                round(sum(latencies) / len(latencies), 1) if latencies else None
            ),
            "median_decision_seconds": (
                round(latencies[len(latencies) // 2], 1) if latencies else None
            ),
        }

    # ── WebSocket 一次性 ticket ──
    def create_ws_ticket(
        self,
        ticket_hash: str,
        user_id: str,
        created_at: datetime,
        expires_at: datetime,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO ws_tickets(ticket_hash, user_id, created_at, expires_at)
            VALUES (?,?,?,?)
            """,
            (ticket_hash, user_id, created_at.isoformat(), expires_at.isoformat()),
        )
        self.conn.commit()

    def consume_ws_ticket(self, ticket_hash: str, now: datetime) -> str | None:
        row = self.conn.execute(
            "SELECT * FROM ws_tickets WHERE ticket_hash=?", (ticket_hash,)
        ).fetchone()
        if row is None or row["used_at"] is not None:
            return None
        expires_at = parse_iso_utc(row["expires_at"])
        if expires_at is None:
            return None
        if expires_at <= now:
            return None
        self.conn.execute(
            "UPDATE ws_tickets SET used_at=? WHERE ticket_hash=?",
            (now.isoformat(), ticket_hash),
        )
        self.conn.commit()
        return row["user_id"]

    # ── 登录限流 ──
    def login_locked_until(self, throttle_key: str, now: datetime) -> datetime | None:
        row = self.conn.execute(
            "SELECT locked_until FROM login_throttle WHERE throttle_key=?",
            (throttle_key,),
        ).fetchone()
        if row is None or row["locked_until"] is None:
            return None
        locked_until = parse_iso_utc(row["locked_until"])
        if locked_until is None:
            return None
        return locked_until if locked_until > now else None

    def record_login_failure(
        self,
        throttle_key: str,
        now: datetime,
        *,
        window_seconds: int,
        max_failures: int,
        lock_seconds: int,
    ) -> datetime | None:
        with self.conn:
            row = self.conn.execute(
                "SELECT * FROM login_throttle WHERE throttle_key=?",
                (throttle_key,),
            ).fetchone()
            window_start = now
            failures = 1
            if row is not None:
                previous = parse_iso_utc(row["window_start"]) or now
                if previous > now - timedelta(seconds=window_seconds):
                    window_start = previous
                    failures = int(row["failures"]) + 1
            locked_until = (
                now + timedelta(seconds=lock_seconds)
                if failures >= max_failures
                else None
            )
            self.conn.execute(
                """
                INSERT INTO login_throttle(throttle_key, failures, window_start, locked_until)
                VALUES (?,?,?,?)
                ON CONFLICT(throttle_key) DO UPDATE SET
                    failures=excluded.failures,
                    window_start=excluded.window_start,
                    locked_until=excluded.locked_until
                """,
                (
                    throttle_key,
                    failures,
                    window_start.isoformat(),
                    locked_until.isoformat() if locked_until else None,
                ),
            )
        return locked_until

    def reset_login_failures(self, throttle_key: str) -> None:
        self.conn.execute(
            "DELETE FROM login_throttle WHERE throttle_key=?", (throttle_key,)
        )
        self.conn.commit()

    # ── 审计日志 ──
    def append_audit_log(self, entry: AuditLogEntry) -> None:
        self.conn.execute(
            """
            INSERT OR IGNORE INTO audit_logs
                (id, org_id, actor_user_id, action, target_type, target_id,
                 ip, user_agent, metadata, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (
                entry.id,
                entry.org_id,
                entry.actor_user_id,
                entry.action,
                entry.target_type,
                entry.target_id,
                entry.ip,
                entry.user_agent,
                json.dumps(entry.metadata, ensure_ascii=False, default=str),
                entry.created_at.isoformat(),
            ),
        )
        self.conn.commit()

    def list_audit_logs(self, org_id: str, limit: int = 100) -> list[AuditLogEntry]:
        rows = self.conn.execute(
            """
            SELECT * FROM audit_logs
            WHERE org_id=?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (org_id, max(1, min(limit, 500))),
        ).fetchall()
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
                metadata=json.loads(row["metadata"] or "{}"),
                created_at=parse_iso_utc(row["created_at"]),
            )
            for row in rows
        ]

    # ── 学习者 ──
    def _save_model_no_commit(self, model: LearnerModel) -> None:
        now = utcnow().isoformat()
        self.conn.execute(
            "INSERT OR IGNORE INTO learners(learner_id, created_at, metadata) VALUES (?,?,?)",
            (model.learner_id, now, json.dumps(model.metadata)),
        )
        for state in model.knowledge_states.values():
            self.conn.execute(
                """
                INSERT INTO knowledge_states
                    (learner_id, knowledge_id, mastery, alpha, beta, attempts,
                     correct_count, streak, last_attempt, version)
                VALUES (?,?,?,?,?,?,?,?,?,1)
                ON CONFLICT(learner_id, knowledge_id) DO UPDATE SET
                    mastery=excluded.mastery, alpha=excluded.alpha, beta=excluded.beta,
                    attempts=excluded.attempts, correct_count=excluded.correct_count,
                    streak=excluded.streak, last_attempt=excluded.last_attempt,
                    version=knowledge_states.version+1
                """,
                (
                    model.learner_id,
                    state.knowledge_id,
                    state.mastery,
                    state.alpha,
                    state.beta,
                    state.attempts,
                    state.correct_count,
                    state.streak,
                    state.last_attempt.isoformat() if state.last_attempt else None,
                ),
            )

    def save_model(self, model: LearnerModel) -> None:
        with self.conn:
            self._save_model_no_commit(model)

    def load_model(self, learner_id: str) -> LearnerModel | None:
        row = self.conn.execute(
            "SELECT learner_id FROM learners WHERE learner_id=?", (learner_id,)
        ).fetchone()
        if row is None:
            return None

        model = LearnerModel(learner_id)
        for state_row in self.conn.execute(
            "SELECT * FROM knowledge_states WHERE learner_id=?", (learner_id,)
        ):
            last_attempt = state_row["last_attempt"]
            model.knowledge_states[state_row["knowledge_id"]] = KnowledgeState(
                knowledge_id=state_row["knowledge_id"],
                mastery=state_row["mastery"],
                alpha=state_row["alpha"],
                beta=state_row["beta"],
                attempts=state_row["attempts"],
                correct_count=state_row["correct_count"],
                streak=state_row["streak"],
                last_attempt=parse_iso_utc(last_attempt),
            )
        return model

    # ── 复习排期（SM-2） ──
    def _save_reviews_no_commit(
        self, learner_id: str, items: dict[str, ReviewItem]
    ) -> None:
        """整组覆盖：排期是派生状态，删除后重写比逐条 diff 简单可靠。"""
        self.conn.execute("DELETE FROM review_items WHERE learner_id=?", (learner_id,))
        for item in items.values():
            self.conn.execute(
                """
                INSERT INTO review_items
                    (learner_id, knowledge_id, easiness_factor, interval_days,
                     repetition, next_review, last_review, total_reviews)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    learner_id,
                    item.knowledge_id,
                    item.easiness_factor,
                    item.interval_days,
                    item.repetition,
                    item.next_review.isoformat(),
                    item.last_review.isoformat() if item.last_review else None,
                    item.total_reviews,
                ),
            )

    def save_reviews(self, learner_id: str, items: dict[str, ReviewItem]) -> None:
        with self.conn:
            self._save_reviews_no_commit(learner_id, items)

    def load_reviews(self, learner_id: str) -> dict[str, ReviewItem]:
        rows = self.conn.execute(
            "SELECT * FROM review_items WHERE learner_id=?", (learner_id,)
        ).fetchall()
        result: dict[str, ReviewItem] = {}
        for row in rows:
            last_review = row["last_review"]
            result[row["knowledge_id"]] = ReviewItem(
                knowledge_id=row["knowledge_id"],
                easiness_factor=row["easiness_factor"],
                interval_days=row["interval_days"],
                repetition=row["repetition"],
                next_review=parse_iso_utc(row["next_review"]) or utcnow(),
                last_review=parse_iso_utc(last_review),
                total_reviews=row["total_reviews"],
            )
        return result

    # ── 题库与答题记录 ──
    def seed_questions(self, questions: list[Question]) -> int:
        """幂等导入种子题库，只写**内容有变化**的题；返回实际写入条数。

        之前每次启动都无条件 upsert 全部题目，还把「入参条数」当成写入条数
        返回，日志里永远是「seeded 180」，看不出到底有没有变化。
        """
        changed = 0
        with self.conn:
            existing = {
                row["id"]: self._question_signature_from_row(row)
                for row in self.conn.execute("SELECT * FROM questions")
            }
            for question in questions:
                if existing.get(question.id) == _question_signature(question):
                    continue
                self.conn.execute(
                    """
                    INSERT INTO questions
                        (id, knowledge_id, grade, type, stem, options, answer,
                         accepted, explanation, difficulty, source, version)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET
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
                    ),
                )
                changed += 1
        return changed

    @staticmethod
    def _question_signature_from_row(row: sqlite3.Row) -> tuple:
        return (
            row["knowledge_id"],
            row["grade"],
            row["type"],
            row["stem"],
            row["options"],
            row["answer"],
            row["accepted"],
            row["explanation"],
            row["difficulty"],
            row["source"],
            row["version"],
        )

    def _question_from_row(self, row: sqlite3.Row) -> Question:
        return Question(
            id=row["id"],
            knowledge_id=row["knowledge_id"],
            grade=row["grade"],
            type=QuestionType(row["type"]),
            stem=row["stem"],
            options=json.loads(row["options"]),
            answer=row["answer"],
            accepted=json.loads(row["accepted"]),
            explanation=row["explanation"],
            difficulty=row["difficulty"],
            source=row["source"],
            version=row["version"],
        )

    def get_question(self, question_id: str) -> Question | None:
        row = self.conn.execute(
            "SELECT * FROM questions WHERE id=?", (question_id,)
        ).fetchone()
        return self._question_from_row(row) if row else None

    def list_questions(
        self,
        knowledge_id: str | None = None,
        grade: int | None = None,
        limit: int = 100,
    ) -> list[Question]:
        clauses: list[str] = []
        params: list[object] = []
        if knowledge_id:
            clauses.append("knowledge_id=?")
            params.append(knowledge_id)
        if grade is not None:
            clauses.append("grade=?")
            params.append(grade)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        rows = self.conn.execute(
            f"SELECT * FROM questions {where} ORDER BY grade, difficulty, id LIMIT ?",
            params,
        ).fetchall()
        return [self._question_from_row(row) for row in rows]

    def save_attempt(self, attempt: Attempt) -> bool:
        """写入成功返回 True；幂等键冲突返回 False（由上层读取已有记录）。"""
        cursor = self.conn.execute(
            """
            INSERT OR IGNORE INTO attempts
                (id, learner_id, question_id, knowledge_id, answer,
                 is_correct, time_spent_seconds, created_at,
                 idempotency_key, request_fingerprint)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (
                attempt.id,
                attempt.learner_id,
                attempt.question_id,
                attempt.knowledge_id,
                attempt.answer,
                int(attempt.is_correct),
                attempt.time_spent_seconds,
                attempt.created_at.isoformat(),
                attempt.idempotency_key,
                attempt.request_fingerprint,
            ),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    @staticmethod
    def _attempt_from_row(row: sqlite3.Row) -> Attempt:
        return Attempt(
            id=row["id"],
            learner_id=row["learner_id"],
            question_id=row["question_id"],
            knowledge_id=row["knowledge_id"],
            answer=row["answer"],
            is_correct=bool(row["is_correct"]),
            time_spent_seconds=row["time_spent_seconds"],
            created_at=parse_iso_utc(row["created_at"]) or utcnow(),
            idempotency_key=row["idempotency_key"],
            request_fingerprint=row["request_fingerprint"],
        )

    def get_attempt_by_idempotency(
        self, learner_id: str, idempotency_key: str
    ) -> Attempt | None:
        row = self.conn.execute(
            "SELECT * FROM attempts WHERE learner_id=? AND idempotency_key=?",
            (learner_id, idempotency_key),
        ).fetchone()
        return self._attempt_from_row(row) if row else None

    def count_question_attempts(self, learner_id: str, question_id: str) -> int:
        """这道题此前被该学生提交过几次；用于判断是否首次作答。"""
        return int(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM attempts WHERE learner_id=? AND question_id=?",
                (learner_id, question_id),
            ).fetchone()["n"]
        )

    def list_attempts(self, learner_id: str, limit: int = 50) -> list[Attempt]:
        rows = self.conn.execute(
            """
            SELECT * FROM attempts
            WHERE learner_id=?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (learner_id, max(1, min(limit, 500))),
        ).fetchall()
        return [self._attempt_from_row(row) for row in rows]

    # ── 一次答题的原子提交 ──
    def begin_submission(
        self,
        learner_id: str,
        idempotency_key: str | None,
        request_fingerprint: str | None,
    ) -> tuple[Attempt | None, LearnerModel | None, dict[str, ReviewItem]]:
        """开启写事务并读取当前学习者状态。

        返回 (existing, model, reviews)：
        - existing 非空表示幂等重放，事务已回滚；
        - 否则事务保持打开，调用方完成计算后必须调用 finish/rollback。
        """
        if self.conn.in_transaction:
            self.conn.rollback()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if idempotency_key:
                existing = self.get_attempt_by_idempotency(
                    learner_id, idempotency_key
                )
                if existing is not None:
                    if existing.request_fingerprint != request_fingerprint:
                        raise IdempotencyConflictError(idempotency_key)
                    self.conn.rollback()
                    return existing, None, {}
            model = self.load_model(learner_id) or LearnerModel(learner_id)
            reviews = self.load_reviews(learner_id)
            return None, model, reviews
        except BaseException:
            self.conn.rollback()
            raise

    def finish_submission(
        self,
        attempt: Attempt,
        model: LearnerModel,
        reviews: dict[str, ReviewItem],
        events: list[Event],
        jobs: list[JobRecord] | None = None,
        agent_states: dict[str, dict] | None = None,
    ) -> bool:
        """原子写入 attempt + mastery + review + events(+ outbox 任务 + Agent 状态快照)。"""
        try:
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO attempts
                    (id, learner_id, question_id, knowledge_id, answer,
                     is_correct, time_spent_seconds, created_at,
                     idempotency_key, request_fingerprint)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    attempt.id,
                    attempt.learner_id,
                    attempt.question_id,
                    attempt.knowledge_id,
                    attempt.answer,
                    int(attempt.is_correct),
                    attempt.time_spent_seconds,
                    attempt.created_at.isoformat(),
                    attempt.idempotency_key,
                    attempt.request_fingerprint,
                ),
            )
            if cursor.rowcount != 1:
                self.conn.rollback()
                return False
            self._save_model_no_commit(model)
            self._save_reviews_no_commit(model.learner_id, reviews)
            self._append_events_no_commit(events)
            if jobs:
                # 事务性 outbox：任务和业务数据一起提交，要么都有要么都没有
                self._insert_jobs_no_commit(jobs)
            if agent_states:
                # Agent 内部状态和业务数据同事务落库：重启后提示阶梯不重置
                self._save_agent_states_no_commit(
                    model.learner_id, agent_states, attempt.created_at
                )
            self.conn.commit()
            return True
        except BaseException:
            self.conn.rollback()
            raise

    def rollback_submission(self) -> None:
        if self.conn.in_transaction:
            self.conn.rollback()

    def _append_events_no_commit(self, events: list[Event]) -> None:
        for event in events:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO events
                    (id, type, source, learner_id, correlation_id, timestamp, data)
                VALUES (?,?,?,?,?,?,?)
                """,
                (
                    event.id,
                    event.type.value,
                    event.source,
                    event.learner_id,
                    event.correlation_id,
                    event.timestamp.isoformat(),
                    json.dumps(event.data, ensure_ascii=False, default=str),
                ),
            )

    # ── 事件 ──
    def append_event(self, event: Event) -> None:
        with self.conn:
            self._append_events_no_commit([event])

    def count_events(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"])

    def get_events(self, learner_id: str, limit: int = 50) -> list[Event]:
        """按时间正序返回某个学习者的最近事件（重启后仍可查）。"""
        rows = self.conn.execute(
            """
            SELECT * FROM events
            WHERE learner_id=?
            ORDER BY timestamp DESC, id DESC
            LIMIT ?
            """,
            (learner_id, max(1, limit)),
        ).fetchall()
        events: list[Event] = []
        for row in reversed(rows):
            events.append(
                Event(
                    id=row["id"],
                    type=EventType(row["type"]),
                    source=row["source"],
                    learner_id=row["learner_id"],
                    correlation_id=row["correlation_id"],
                    timestamp=parse_iso_utc(row["timestamp"]) or utcnow(),
                    data=json.loads(row["data"]),
                )
            )
        return events
