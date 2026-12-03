"""P1：事务性 outbox + 后台任务 worker。

覆盖：任务与提交同事务落库、抢占不重复、失败退避重试、超限进死信、
worker 崩溃后 running 任务被回收、到期复习提醒由后台投递。
"""

from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.config import Settings
from app.core.content import Question, QuestionType
from app.core.jobs import DEAD, DONE, KIND_DUE_REVIEW, KIND_LLM_ENRICHMENT, PENDING, JobRecord
from app.core.learner_model import LearnerModel
from app.core.spaced_repetition import ReviewItem
from app.jobs import JobRunner
from app.maintenance import run_once as maintenance_run_once
from app.orchestrator import AgentOrchestrator
from app.store import SqliteStore
from app.store_base import SqliteStoreAdapter
from app.ws_manager import ConnectionManager

NOW = datetime(2026, 1, 1, 9, 0, 0, tzinfo=UTC)


def _temp_db() -> Path:
    fd, raw_path = tempfile.mkstemp(prefix="multiagent-jobs-", suffix=".db")
    os.close(fd)
    return Path(raw_path)


async def _seed(adapter: SqliteStoreAdapter) -> None:
    await adapter.seed_questions(
        [
            Question(
                id="q-jobs-1",
                knowledge_id="linear_eq",
                grade=7,
                type=QuestionType.FILL,
                stem="2x=4，x=?",
                answer="2",
                accepted=["x=2"],
                explanation="两边除以 2。",
            )
        ]
    )


async def test_submission_writes_job_in_same_transaction() -> None:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        await _seed(adapter)
        settings = Settings(tutor_llm_for_answers=True, jobs_enabled=True)
        orch = AgentOrchestrator(store=adapter, settings=settings)

        await orch.submit_question("s1", "q-jobs-1", "2", idempotency_key="k1")

        stats = await adapter.job_stats()
        assert stats[PENDING] == 1

        # 同一个 key 重放：不能再排一条
        await orch.submit_question("s1", "q-jobs-1", "2", idempotency_key="k1")
        stats = await adapter.job_stats()
        assert stats[PENDING] == 1
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_worker_claims_runs_and_marks_done() -> None:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        seen: list[dict] = []

        async def handler(payload: dict) -> None:
            seen.append(payload)

        await adapter.enqueue_jobs(
            [JobRecord.new(KIND_LLM_ENRICHMENT, {"learner_id": "s1"})]
        )
        runner = JobRunner(adapter, {KIND_LLM_ENRICHMENT: handler})
        assert await runner.run_once() == 1
        assert seen == [{"learner_id": "s1"}]
        assert (await adapter.job_stats())[DONE] == 1
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_failed_job_retries_then_goes_dead() -> None:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    clock = {"now": NOW}
    try:
        calls = {"n": 0}

        async def always_fail(payload: dict) -> None:
            calls["n"] += 1
            raise RuntimeError("boom")

        await adapter.enqueue_jobs(
            [JobRecord.new("flaky", {}, max_attempts=2, run_after=NOW)]
        )
        runner = JobRunner(
            adapter,
            {"flaky": always_fail},
            clock=lambda: clock["now"],
            retry_backoff_seconds=1.0,
        )

        await runner.run_once()
        assert calls["n"] == 1
        stats = await adapter.job_stats()
        assert stats[PENDING] == 1, "第一次失败应回到 pending 等待重试"

        clock["now"] = NOW + timedelta(seconds=5)
        await runner.run_once()
        assert calls["n"] == 2
        stats = await adapter.job_stats()
        assert stats[DEAD] == 1, "重试次数耗尽应进死信"
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_stale_running_job_is_reclaimed() -> None:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    clock = {"now": NOW}
    try:
        await adapter.enqueue_jobs([JobRecord.new("slow", {}, run_after=NOW)])

        # 模拟 worker 抢到任务后崩溃：状态停在 running
        claimed = await adapter.claim_jobs(10, clock["now"], stale_after_seconds=60)
        assert len(claimed) == 1
        assert claimed[0].attempts == 1

        # 立刻再抢：锁还没过期，抢不到
        assert await adapter.claim_jobs(10, clock["now"], stale_after_seconds=60) == []

        # 超过 stale 时间后可以被重新抢占
        clock["now"] = NOW + timedelta(seconds=120)
        reclaimed = await adapter.claim_jobs(10, clock["now"], stale_after_seconds=60)
        assert len(reclaimed) == 1
        assert reclaimed[0].attempts == 2
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_dedupe_key_prevents_duplicate_jobs() -> None:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        first = await adapter.enqueue_jobs(
            [JobRecord.new(KIND_DUE_REVIEW, {"learner_id": "s1"}, dedupe_key="review:s1:2026-01-01")]
        )
        second = await adapter.enqueue_jobs(
            [JobRecord.new(KIND_DUE_REVIEW, {"learner_id": "s1"}, dedupe_key="review:s1:2026-01-01")]
        )
        assert first == 1
        assert second == 0
        assert (await adapter.job_stats())[PENDING] == 1
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_due_review_is_enqueued_and_delivered_by_worker() -> None:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        # 造一个已经到期的复习项
        model = LearnerModel("s1")
        model.update_mastery("linear_eq", True)
        await adapter.save_model(model)
        await adapter.save_reviews(
            "s1",
            {
                "linear_eq": ReviewItem(
                    knowledge_id="linear_eq",
                    next_review=NOW - timedelta(days=1),
                    last_review=NOW - timedelta(days=2),
                )
            },
        )
        orch = AgentOrchestrator(store=adapter)
        runner = JobRunner(adapter, orch.job_handlers())

        settings = Settings()
        results = await maintenance_run_once(adapter, settings, ConnectionManager())
        assert results.get("due_review_enqueued") == 1

        assert await runner.run_once() == 1
        events = await adapter.get_events("s1")
        scheduled = [e for e in events if e.type.value == "curriculum.review_scheduled"]
        assert scheduled, "后台应投递到期复习事件"
        assert scheduled[-1].data["trigger"] == "scheduled"
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


def test_app_lifespan_starts_worker_and_enriches(monkeypatch) -> None:
    """集成验证：lifespan 真的把 worker 拉起来了，讲解由它异步补发。

    注意：`TUTOR_LLM_FOR_ANSWERS` 必须在 TestClient 进入 lifespan **之前**设置，
    因为配置在 lifespan 里一次性读取。
    """
    import time

    from fastapi.testclient import TestClient

    from app.api.main import app

    monkeypatch.setenv("TUTOR_LLM_FOR_ANSWERS", "true")
    monkeypatch.setenv("JOBS_ENABLED", "true")
    monkeypatch.setenv("JOB_WORKER_INTERVAL_SECONDS", "1")

    with TestClient(app) as client:
        bootstrap = client.post(
            "/auth/bootstrap",
            json={
                "org_name": "任务学校",
                "org_slug": "jobs-school",
                "admin_email": "admin@jobs.local",
                "password": "admin-pass-123",
                "display_name": "管理员",
            },
        )
        assert bootstrap.status_code == 201, bootstrap.text
        admin_headers = {"Authorization": f"Bearer {bootstrap.json()['access_token']}"}

        created = client.post(
            "/auth/users",
            headers=admin_headers,
            json={
                "email": "student@jobs.local",
                "password": "student-pass-123",
                "display_name": "学生",
                "role": "student",
            },
        )
        assert created.status_code == 201, created.text
        student_id = created.json()["id"]

        login = client.post(
            "/auth/login",
            json={
                "org_slug": "jobs-school",
                "email": "student@jobs.local",
                "password": "student-pass-123",
            },
        )
        headers = {
            "Authorization": f"Bearer {login.json()['access_token']}",
            "Idempotency-Key": "jobs-app-1",
        }

        submitted = client.post(
            "/submit",
            headers=headers,
            json={"question_id": "q-rational_numbers-2", "answer": "7"},
        )
        assert submitted.status_code == 200, submitted.text
        assert not any(e["data"].get("enriched") for e in submitted.json()["events"])

        enriched = None
        for _ in range(30):
            events = client.get(
                f"/events/{student_id}", headers={"Authorization": headers["Authorization"]}
            ).json()["events"]
            enriched = next((e for e in events if e["data"].get("enriched")), None)
            if enriched:
                break
            time.sleep(0.2)

        assert enriched is not None, "worker 应该在后台补发讲解"
        assert enriched["source"] == "TutorAgent"


# ── A3：任务表清理 ───────────────────────────────────────────────────────


async def test_purge_jobs_only_removes_finished_old_rows() -> None:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        old_done = JobRecord.new("old_done", {})
        old_pending = JobRecord.new("old_pending", {})
        fresh_done = JobRecord.new("fresh_done", {})
        await adapter.enqueue_jobs([old_done, old_pending, fresh_done])
        await adapter.finish_job(old_done.id, DONE)
        await adapter.finish_job(fresh_done.id, DONE)

        inner = adapter._inner
        stale = (NOW - timedelta(days=30)).isoformat()
        inner.conn.execute(
            "UPDATE jobs SET updated_at=? WHERE id IN (?, ?)",
            (stale, old_done.id, old_pending.id),
        )
        inner.conn.commit()

        removed = await adapter.purge_jobs(NOW - timedelta(days=7))
        assert removed == 1, "只应删掉「已完成且过期」的那条"

        remaining = {row["kind"]: row["status"] for row in inner.conn.execute(
            "SELECT kind, status FROM jobs"
        )}
        assert "old_done" not in remaining
        assert remaining["old_pending"] == PENDING
        assert remaining["fresh_done"] == DONE
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


# ── A6：任务重试不重复发讲解 ─────────────────────────────────────────────


async def test_enrichment_retry_does_not_duplicate_answer() -> None:
    from app.orchestrator import AgentOrchestrator as Orchestrator

    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        await _seed(adapter)
        settings = Settings(tutor_llm_for_answers=True, jobs_enabled=True)
        orch = Orchestrator(store=adapter, settings=settings)
        await orch.submit_question("s1", "q-jobs-1", "2", idempotency_key="idem-1")

        runner = JobRunner(adapter, orch.job_handlers())
        assert await runner.run_once() == 1

        first = await adapter.get_events("s1")
        enriched_first = [e for e in first if e.data.get("enriched")]
        assert len(enriched_first) == 1

        # 模拟「任务状态没更新就被重跑」：把这条任务塞回 pending 再跑一次
        inner = adapter._inner
        inner.conn.execute("UPDATE jobs SET status='pending', attempts=0, locked_at=NULL")
        inner.conn.commit()
        assert await runner.run_once() == 1

        second = await adapter.get_events("s1")
        enriched_second = [e for e in second if e.data.get("enriched")]
        assert len(enriched_second) == 1, "重试不应再发一条讲解"
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)
