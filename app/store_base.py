"""持久化抽象层。

- Postgres 走原生异步驱动（asyncpg）；
- SQLite 仍是同步实现，用 `SqliteStoreAdapter` 包成同一套异步接口，
  这样 orchestrator 不需要关心底层数据库；
- 测试里的 `tests/test_store.py` 继续直接使用同步的 `SqliteStore`。

对应教程：04-进阶/14-持久化与并发一致性.md
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, runtime_checkable

from app.core.accounts import AuditLogEntry, Classroom, Organization, Role, SessionRecord, User
from app.core.content import Attempt, Question
from app.core.errors import IdempotencyConflictError
from app.core.events import Event
from app.core.jobs import JobRecord
from app.core.learner_model import LearnerModel
from app.core.reviews import ReviewTask
from app.core.spaced_repetition import ReviewItem
from app.store import SqliteStore


@runtime_checkable
class Store(Protocol):
    """两种后端共用的最小接口（全部异步）。"""

    name: str

    async def healthcheck(self) -> bool: ...

    async def load_model(self, learner_id: str) -> LearnerModel | None: ...

    async def save_model(self, model: LearnerModel) -> None: ...

    async def load_reviews(self, learner_id: str) -> dict[str, ReviewItem]: ...

    async def save_reviews(self, learner_id: str, items: dict[str, ReviewItem]) -> None: ...

    async def append_event(self, event: Event) -> None: ...

    async def count_events(self) -> int: ...

    async def get_events(self, learner_id: str, limit: int = 50) -> list[Event]: ...

    async def seed_questions(self, questions: list[Question]) -> int: ...

    async def get_question(self, question_id: str) -> Question | None: ...

    async def list_questions(
        self,
        knowledge_id: str | None = None,
        grade: int | None = None,
        limit: int = 100,
    ) -> list[Question]: ...

    async def save_attempt(self, attempt: Attempt) -> bool: ...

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
    ) -> tuple[Attempt, list[Event], bool]: ...

    async def save_agent_states(
        self, learner_id: str, states: dict[str, dict], last_event_at: Any = None
    ) -> None: ...

    async def load_agent_states(self, learner_id: str) -> dict[str, dict]: ...

    async def append_conversation(
        self,
        learner_id: str,
        role: str,
        content: str,
        correlation_id: str | None = None,
        created_at: Any = None,
    ) -> None: ...

    async def list_conversations(self, learner_id: str, limit: int = 20) -> list[dict]: ...

    # ── 人在环：复核任务 ──
    async def create_review_task(self, task: ReviewTask) -> None: ...

    async def get_review_task(self, task_id: str) -> ReviewTask | None: ...

    async def list_review_tasks(
        self,
        status: str | None = "pending",
        limit: int = 50,
        learner_ids: list[str] | None = None,
    ) -> list[ReviewTask]: ...

    async def decide_review_task(
        self,
        task_id: str,
        *,
        status: str,
        decision: str,
        final_content: str | None,
        decided_by: str | None,
    ) -> bool: ...

    async def count_review_tasks(self, status: str = "pending") -> int: ...

    async def purge_jobs(self, before: Any) -> int: ...

    async def review_stats(self) -> dict[str, Any]: ...

    async def enqueue_jobs(self, jobs: list[JobRecord]) -> int: ...

    async def claim_jobs(
        self, limit: int, now: Any, stale_after_seconds: int = 600
    ) -> list[JobRecord]: ...

    async def finish_job(
        self, job_id: str, status: str, error: str | None = None
    ) -> None: ...

    async def reschedule_job(
        self, job_id: str, run_after: Any, error: str | None = None
    ) -> None: ...

    async def job_stats(self) -> dict[str, int]: ...

    async def list_due_review_learners(
        self, now: Any, limit: int = 50
    ) -> list[str]: ...

    async def get_attempt_by_idempotency(
        self, learner_id: str, idempotency_key: str
    ) -> Attempt | None: ...

    async def count_question_attempts(
        self, learner_id: str, question_id: str
    ) -> int: ...

    async def list_attempts(self, learner_id: str, limit: int = 50) -> list[Attempt]: ...

    async def count_users(self) -> int: ...

    async def create_organization(self, name: str, slug: str) -> Organization: ...

    async def get_organization(self, org_id: str) -> Organization | None: ...

    async def get_organization_by_slug(self, slug: str) -> Organization | None: ...

    async def create_user(
        self, org_id: str, email: str, password_hash: str, display_name: str, role: Role
    ) -> User: ...

    async def create_organization_with_admin(
        self,
        name: str,
        slug: str,
        email: str,
        password_hash: str,
        display_name: str,
        *,
        require_no_users: bool = False,
    ) -> tuple[Organization, User]: ...

    async def get_user_by_id(self, user_id: str) -> User | None: ...

    async def get_user_by_email(self, org_id: str, email: str) -> User | None: ...

    async def get_user_credentials(
        self, org_id: str, email: str
    ) -> tuple[User, str] | None: ...

    async def list_users(self, org_id: str) -> list[User]: ...

    async def create_class(
        self, org_id: str, name: str, code: str, teacher_id: str | None = None
    ) -> Classroom: ...

    async def get_class(self, class_id: str) -> Classroom | None: ...

    async def get_class_by_code(self, org_id: str, code: str) -> Classroom | None: ...

    async def list_classes_for_user(self, user: User) -> list[Classroom]: ...

    async def add_enrollment(self, class_id: str, user_id: str) -> None: ...

    async def list_class_students(self, class_id: str) -> list[User]: ...

    async def user_in_org(self, user_id: str, org_id: str) -> bool: ...

    async def is_teacher_of_student(self, teacher_id: str, student_id: str) -> bool: ...

    async def create_session(
        self, token_hash: str, user_id: str, created_at: Any, expires_at: Any
    ) -> SessionRecord: ...

    async def get_session(self, token_hash: str) -> SessionRecord | None: ...

    async def revoke_session(self, token_hash: str) -> None: ...

    async def has_active_session(self, user_id: str, now: Any) -> bool: ...

    async def purge_expired(self, now: Any, throttle_before: Any) -> dict[str, int]: ...

    async def purge_history(self, before: Any) -> dict[str, int]: ...

    async def create_ws_ticket(
        self,
        ticket_hash: str,
        user_id: str,
        created_at: Any,
        expires_at: Any,
    ) -> None: ...

    async def consume_ws_ticket(self, ticket_hash: str, now: Any) -> str | None: ...

    async def login_locked_until(self, throttle_key: str, now: Any) -> Any: ...

    async def record_login_failure(
        self,
        throttle_key: str,
        now: Any,
        *,
        window_seconds: int,
        max_failures: int,
        lock_seconds: int,
    ) -> Any: ...

    async def reset_login_failures(self, throttle_key: str) -> None: ...

    async def append_audit_log(self, entry: AuditLogEntry) -> None: ...

    async def list_audit_logs(
        self, org_id: str, limit: int = 100
    ) -> list[AuditLogEntry]: ...

    async def close(self) -> None: ...


class SqliteStoreAdapter:
    """把同步 SqliteStore 适配成 Store；用锁串行化同一个连接的访问。"""

    name = "sqlite"

    def __init__(self, inner: SqliteStore) -> None:
        self._inner = inner
        self._lock = asyncio.Lock()

    async def _call(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        async with self._lock:
            return await asyncio.to_thread(func, *args, **kwargs)

    async def healthcheck(self) -> bool:
        return await self._call(self._inner.healthcheck)

    async def load_model(self, learner_id: str) -> LearnerModel | None:
        return await self._call(self._inner.load_model, learner_id)

    async def save_model(self, model: LearnerModel) -> None:
        await self._call(self._inner.save_model, model)

    async def load_reviews(self, learner_id: str) -> dict[str, ReviewItem]:
        return await self._call(self._inner.load_reviews, learner_id)

    async def save_reviews(self, learner_id: str, items: dict[str, ReviewItem]) -> None:
        await self._call(self._inner.save_reviews, learner_id, items)

    async def append_event(self, event: Event) -> None:
        await self._call(self._inner.append_event, event)

    async def count_events(self) -> int:
        return await self._call(self._inner.count_events)

    async def get_events(self, learner_id: str, limit: int = 50) -> list[Event]:
        return await self._call(self._inner.get_events, learner_id, limit)

    async def seed_questions(self, questions: list[Question]) -> int:
        return await self._call(self._inner.seed_questions, questions)

    async def get_question(self, question_id: str) -> Question | None:
        return await self._call(self._inner.get_question, question_id)

    async def list_questions(
        self,
        knowledge_id: str | None = None,
        grade: int | None = None,
        limit: int = 100,
    ) -> list[Question]:
        return await self._call(
            self._inner.list_questions, knowledge_id, grade, limit
        )

    async def save_attempt(self, attempt: Attempt) -> bool:
        return await self._call(self._inner.save_attempt, attempt)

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
        """在同一个 SQLite 写事务里完成幂等检查和所有落库。

        这里会一直持有 adapter 的锁，回调里不能再调用本 adapter 的其他方法；
        当前提交链路只操作内存中的 LearnerModel，因此是安全的。
        """
        async with self._lock:
            existing, model, reviews = await asyncio.to_thread(
                self._inner.begin_submission,
                learner_id,
                idempotency_key,
                request_fingerprint,
            )
            if existing is not None:
                return existing, [], True
            assert model is not None

            try:
                attempt, events = await build(model, reviews)
                states = snapshot() if snapshot is not None else None
                created = await asyncio.to_thread(
                    self._inner.finish_submission,
                    attempt,
                    model,
                    reviews,
                    events,
                    jobs or [],
                    states or {},
                )
                if created:
                    return attempt, events, False

                current = await asyncio.to_thread(
                    self._inner.get_attempt_by_idempotency,
                    learner_id,
                    idempotency_key,
                )
                if (
                    current is not None
                    and current.request_fingerprint == request_fingerprint
                ):
                    return current, [], True
                raise IdempotencyConflictError(idempotency_key or attempt.id)
            except BaseException:
                await asyncio.to_thread(self._inner.rollback_submission)
                raise

    async def get_attempt_by_idempotency(
        self, learner_id: str, idempotency_key: str
    ) -> Attempt | None:
        return await self._call(
            self._inner.get_attempt_by_idempotency, learner_id, idempotency_key
        )

    async def list_attempts(self, learner_id: str, limit: int = 50) -> list[Attempt]:
        return await self._call(self._inner.list_attempts, learner_id, limit)

    async def count_question_attempts(
        self, learner_id: str, question_id: str
    ) -> int:
        return await self._call(
            self._inner.count_question_attempts, learner_id, question_id
        )

    async def count_users(self) -> int:
        return await self._call(self._inner.count_users)

    # ── 后台任务 ──
    async def enqueue_jobs(self, jobs: list[JobRecord]) -> int:
        if not jobs:
            return 0
        return await self._call(self._inner.enqueue_jobs, jobs)

    async def claim_jobs(
        self, limit: int, now: Any, stale_after_seconds: int = 600
    ) -> list[JobRecord]:
        return await self._call(
            self._inner.claim_jobs, limit, now, stale_after_seconds
        )

    async def finish_job(
        self, job_id: str, status: str, error: str | None = None
    ) -> None:
        await self._call(self._inner.finish_job, job_id, status, error)

    async def reschedule_job(
        self, job_id: str, run_after: Any, error: str | None = None
    ) -> None:
        await self._call(self._inner.reschedule_job, job_id, run_after, error)

    async def job_stats(self) -> dict[str, int]:
        return await self._call(self._inner.job_stats)

    async def list_due_review_learners(self, now: Any, limit: int = 50) -> list[str]:
        return await self._call(self._inner.list_due_review_learners, now, limit)

    # ── Agent 状态 / 对话 ──
    async def save_agent_states(
        self, learner_id: str, states: dict[str, dict], last_event_at: Any = None
    ) -> None:
        if not states:
            return
        await self._call(
            self._inner.save_agent_states, learner_id, states, last_event_at
        )

    async def load_agent_states(self, learner_id: str) -> dict[str, dict]:
        return await self._call(self._inner.load_agent_states, learner_id)

    async def append_conversation(
        self,
        learner_id: str,
        role: str,
        content: str,
        correlation_id: str | None = None,
        created_at: Any = None,
    ) -> None:
        await self._call(
            self._inner.append_conversation,
            learner_id,
            role,
            content,
            correlation_id,
            created_at,
        )

    async def list_conversations(self, learner_id: str, limit: int = 20) -> list[dict]:
        return await self._call(self._inner.list_conversations, learner_id, limit)

    # ── 人在环：复核任务 ──
    async def create_review_task(self, task: ReviewTask) -> None:
        await self._call(self._inner.create_review_task, task)

    async def get_review_task(self, task_id: str) -> ReviewTask | None:
        return await self._call(self._inner.get_review_task, task_id)

    async def list_review_tasks(
        self,
        status: str | None = "pending",
        limit: int = 50,
        learner_ids: list[str] | None = None,
    ) -> list[ReviewTask]:
        return await self._call(
            self._inner.list_review_tasks, status, limit, learner_ids
        )

    async def decide_review_task(
        self,
        task_id: str,
        *,
        status: str,
        decision: str,
        final_content: str | None,
        decided_by: str | None,
    ) -> bool:
        return await self._call(
            self._inner.decide_review_task,
            task_id,
            status=status,
            decision=decision,
            final_content=final_content,
            decided_by=decided_by,
        )

    async def count_review_tasks(self, status: str = "pending") -> int:
        return await self._call(self._inner.count_review_tasks, status)

    async def purge_jobs(self, before: Any) -> int:
        return await self._call(self._inner.purge_jobs, before)

    async def review_stats(self) -> dict[str, Any]:
        return await self._call(self._inner.review_stats)

    async def create_organization(self, name: str, slug: str) -> Organization:
        return await self._call(self._inner.create_organization, name, slug)

    async def get_organization(self, org_id: str) -> Organization | None:
        return await self._call(self._inner.get_organization, org_id)

    async def get_organization_by_slug(self, slug: str) -> Organization | None:
        return await self._call(self._inner.get_organization_by_slug, slug)

    async def create_user(
        self, org_id: str, email: str, password_hash: str, display_name: str, role: Role
    ) -> User:
        return await self._call(
            self._inner.create_user,
            org_id,
            email,
            password_hash,
            display_name,
            role,
        )

    async def get_user_by_id(self, user_id: str) -> User | None:
        return await self._call(self._inner.get_user_by_id, user_id)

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
        return await self._call(
            self._inner.create_organization_with_admin,
            name,
            slug,
            email,
            password_hash,
            display_name,
            require_no_users=require_no_users,
        )

    async def get_user_by_email(self, org_id: str, email: str) -> User | None:
        return await self._call(self._inner.get_user_by_email, org_id, email)

    async def get_user_credentials(
        self, org_id: str, email: str
    ) -> tuple[User, str] | None:
        return await self._call(self._inner.get_user_credentials, org_id, email)

    async def list_users(self, org_id: str) -> list[User]:
        return await self._call(self._inner.list_users, org_id)

    async def create_class(
        self, org_id: str, name: str, code: str, teacher_id: str | None = None
    ) -> Classroom:
        return await self._call(
            self._inner.create_class, org_id, name, code, teacher_id
        )

    async def get_class(self, class_id: str) -> Classroom | None:
        return await self._call(self._inner.get_class, class_id)

    async def get_class_by_code(self, org_id: str, code: str) -> Classroom | None:
        return await self._call(self._inner.get_class_by_code, org_id, code)

    async def list_classes_for_user(self, user: User) -> list[Classroom]:
        return await self._call(self._inner.list_classes_for_user, user)

    async def add_enrollment(self, class_id: str, user_id: str) -> None:
        await self._call(self._inner.add_enrollment, class_id, user_id)

    async def list_class_students(self, class_id: str) -> list[User]:
        return await self._call(self._inner.list_class_students, class_id)

    async def user_in_org(self, user_id: str, org_id: str) -> bool:
        return await self._call(self._inner.user_in_org, user_id, org_id)

    async def is_teacher_of_student(self, teacher_id: str, student_id: str) -> bool:
        return await self._call(
            self._inner.is_teacher_of_student, teacher_id, student_id
        )

    async def create_session(
        self, token_hash: str, user_id: str, created_at: Any, expires_at: Any
    ) -> SessionRecord:
        return await self._call(
            self._inner.create_session, token_hash, user_id, created_at, expires_at
        )

    async def get_session(self, token_hash: str) -> SessionRecord | None:
        return await self._call(self._inner.get_session, token_hash)

    async def revoke_session(self, token_hash: str) -> None:
        await self._call(self._inner.revoke_session, token_hash)

    async def has_active_session(self, user_id: str, now: Any) -> bool:
        return await self._call(self._inner.has_active_session, user_id, now)

    async def purge_expired(self, now: Any, throttle_before: Any) -> dict[str, int]:
        return await self._call(self._inner.purge_expired, now, throttle_before)

    async def purge_history(self, before: Any) -> dict[str, int]:
        return await self._call(self._inner.purge_history, before)

    async def create_ws_ticket(
        self,
        ticket_hash: str,
        user_id: str,
        created_at: Any,
        expires_at: Any,
    ) -> None:
        await self._call(
            self._inner.create_ws_ticket,
            ticket_hash,
            user_id,
            created_at,
            expires_at,
        )

    async def consume_ws_ticket(self, ticket_hash: str, now: Any) -> str | None:
        return await self._call(self._inner.consume_ws_ticket, ticket_hash, now)

    async def login_locked_until(self, throttle_key: str, now: Any) -> Any:
        return await self._call(self._inner.login_locked_until, throttle_key, now)

    async def record_login_failure(
        self,
        throttle_key: str,
        now: Any,
        *,
        window_seconds: int,
        max_failures: int,
        lock_seconds: int,
    ) -> Any:
        return await self._call(
            self._inner.record_login_failure,
            throttle_key,
            now,
            window_seconds=window_seconds,
            max_failures=max_failures,
            lock_seconds=lock_seconds,
        )

    async def reset_login_failures(self, throttle_key: str) -> None:
        await self._call(self._inner.reset_login_failures, throttle_key)

    async def append_audit_log(self, entry: AuditLogEntry) -> None:
        await self._call(self._inner.append_audit_log, entry)

    async def list_audit_logs(
        self, org_id: str, limit: int = 100
    ) -> list[AuditLogEntry]:
        return await self._call(self._inner.list_audit_logs, org_id, limit)

    async def close(self) -> None:
        await self._call(self._inner.close)
