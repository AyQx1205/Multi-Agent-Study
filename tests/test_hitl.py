"""P5：LangGraph 多阶段工作流 + 人在环（HITL）。

流程：draft → guard ─┬─ 通过 ──→ deliver
                    └─ 可疑 → human_review(interrupt) → 老师决策 → deliver

要验证的是：
1. 安全回答不打断流程；
2. 疑似泄题的回答**不会**直接到学生手里，而是挂起等老师；
3. 老师 approve / edit / reject 三种决策都能正确落到学生侧；
4. 图状态丢了（进程重启）也能靠落库草稿恢复，不丢单。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from app.config import Settings
from app.core.content import Question, QuestionType
from app.core.errors import ReviewAlreadyDecidedError
from app.core.events import EventType
from app.llm.client import MockLLM
from app.orchestration.qa_workflow import QAWorkflow
from app.orchestrator import AgentOrchestrator
from app.store import SqliteStore
from app.store_base import SqliteStoreAdapter

LEAKY = "答案是 7，所以 x = 7。"
SAFE = "你觉得这道题最关键的条件是哪一个？"


def _temp_db() -> Path:
    fd, raw_path = tempfile.mkstemp(prefix="multiagent-hitl-", suffix=".db")
    os.close(fd)
    return Path(raw_path)


class _FakeTutor:
    def __init__(self, text: str) -> None:
        self.text = text

    async def draft_answer(self, **_kwargs):
        return self.text


async def _orchestrator(text: str) -> tuple[AgentOrchestrator, SqliteStoreAdapter, Path]:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    await adapter.seed_questions(
        [
            Question(
                id="q-hitl-1",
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
    orch = AgentOrchestrator(
        store=adapter,
        llm=MockLLM(final_text=text),
        settings=Settings(langgraph_enabled=True, human_review_enabled=True),
    )
    return orch, adapter, path


# ── 图本身 ────────────────────────────────────────────────────────────────


async def test_safe_answer_flows_through_without_interrupt() -> None:
    workflow = QAWorkflow(_FakeTutor(SAFE))
    state, interrupts = await workflow.run(
        {"learner_id": "s1", "knowledge_id": "linear_eq", "question": "为什么？"},
        "thread-safe",
    )
    assert not interrupts
    assert state["final_text"] == SAFE
    assert state["reviewed"] is False


async def test_leaky_answer_interrupts_for_human_review() -> None:
    workflow = QAWorkflow(_FakeTutor(LEAKY))
    state, interrupts = await workflow.run(
        {"learner_id": "s1", "knowledge_id": "linear_eq", "question": "答案是多少？"},
        "thread-leaky",
    )
    assert interrupts, "疑似泄题的回答必须挂起等人工"
    assert state["draft"] == LEAKY
    assert state["guard_reason"].startswith("leak")


async def test_resume_approve_edit_and_reject() -> None:
    # 通过：原样发给学生
    workflow = QAWorkflow(_FakeTutor(LEAKY))
    await workflow.run({"learner_id": "s1", "question": "q"}, "t-approve")
    state = await workflow.resume("t-approve", {"decision": "approve"})
    assert state["final_text"] == LEAKY
    assert state["reviewed"] is True

    # 改写：用老师给的文本
    workflow2 = QAWorkflow(_FakeTutor(LEAKY))
    await workflow2.run({"learner_id": "s1", "question": "q"}, "t-edit")
    state2 = await workflow2.resume(
        "t-edit", {"decision": "edit", "content": "你先自己算一遍，卡在哪一步？"}
    )
    assert state2["final_text"] == "你先自己算一遍，卡在哪一步？"

    # 打回：给安全模板
    workflow3 = QAWorkflow(_FakeTutor(LEAKY))
    await workflow3.run({"learner_id": "s1", "question": "q"}, "t-reject")
    state3 = await workflow3.resume("t-reject", {"decision": "reject"})
    assert "答案是" not in state3["final_text"]
    assert state3["final_text"].endswith("？")


# ── 编排器集成 ───────────────────────────────────────────────────────────


async def test_leaky_answer_creates_review_task_not_student_answer() -> None:
    orch, adapter, path = await _orchestrator(LEAKY)
    try:
        events = await orch.ask_question("s1", "linear_eq", "答案是多少？")
        kinds = [event.type for event in events]
        assert EventType.REVIEW_REQUESTED in kinds

        teaching = [
            event
            for event in events
            if event.type is EventType.TEACHING_RESPONSE
            and event.data.get("pending_review")
        ]
        assert teaching, "学生应该先收到「待确认」占位"
        assert LEAKY not in teaching[0].data["response"], "可疑内容不能直接发给学生"

        tasks = await adapter.list_review_tasks("pending")
        assert len(tasks) == 1
        assert tasks[0].payload["draft"] == LEAKY
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_approve_delivers_original_answer() -> None:
    orch, adapter, path = await _orchestrator(LEAKY)
    try:
        await orch.ask_question("s1", "linear_eq", "答案是多少？")
        task = (await adapter.list_review_tasks("pending"))[0]

        result = await orch.decide_review(
            task.id, decision="approve", reviewer_id="teacher-1"
        )
        assert result["status"] == "approved"

        stored = await adapter.get_events("s1")
        delivered = [
            event
            for event in stored
            if event.type is EventType.TEACHING_RESPONSE
            and event.data.get("delivered_after_review")
        ]
        assert delivered and delivered[-1].data["response"] == LEAKY

        turns = await adapter.list_conversations("s1", limit=10)
        assert turns[-1]["role"] == "tutor"
        assert turns[-1]["content"] == LEAKY
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_edit_delivers_teacher_text() -> None:
    orch, adapter, path = await _orchestrator(LEAKY)
    try:
        await orch.ask_question("s1", "linear_eq", "答案是多少？")
        task = (await adapter.list_review_tasks("pending"))[0]
        edited = "先别急着看答案：你觉得两边应该同时除以几？"

        await orch.decide_review(
            task.id, decision="edit", content=edited, reviewer_id="teacher-1"
        )
        stored = await adapter.get_events("s1")
        delivered = [
            event
            for event in stored
            if event.type is EventType.TEACHING_RESPONSE
            and event.data.get("delivered_after_review")
        ]
        assert delivered[-1].data["response"] == edited
        assert (await adapter.get_review_task(task.id)).status == "edited"
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_reject_delivers_safe_template() -> None:
    orch, adapter, path = await _orchestrator(LEAKY)
    try:
        await orch.ask_question("s1", "linear_eq", "答案是多少？")
        task = (await adapter.list_review_tasks("pending"))[0]
        await orch.decide_review(task.id, decision="reject", reviewer_id="teacher-1")

        stored = await adapter.get_events("s1")
        delivered = [
            event
            for event in stored
            if event.type is EventType.TEACHING_RESPONSE
            and event.data.get("delivered_after_review")
        ]
        assert "答案是" not in delivered[-1].data["response"]
        assert (await adapter.get_review_task(task.id)).status == "rejected"
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_double_decision_is_rejected() -> None:
    orch, adapter, path = await _orchestrator(LEAKY)
    try:
        await orch.ask_question("s1", "linear_eq", "答案是多少？")
        task = (await adapter.list_review_tasks("pending"))[0]
        await orch.decide_review(task.id, decision="approve", reviewer_id="t1")
        with pytest.raises(ReviewAlreadyDecidedError):
            await orch.decide_review(task.id, decision="reject", reviewer_id="t2")
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_decision_survives_missing_checkpoint() -> None:
    """换一个 orchestrator（图状态在内存里，模拟进程重启）也能完成复核。"""
    orch, adapter, path = await _orchestrator(LEAKY)
    try:
        await orch.ask_question("s1", "linear_eq", "答案是多少？")
        task = (await adapter.list_review_tasks("pending"))[0]

        restarted = AgentOrchestrator(
            store=adapter,
            llm=MockLLM(final_text=LEAKY),
            settings=Settings(langgraph_enabled=True, human_review_enabled=True),
        )
        assert restarted.qa is not None
        assert restarted.qa.has_checkpoint(task.run_id) is False

        result = await restarted.decide_review(
            task.id, decision="approve", reviewer_id="teacher-1"
        )
        # 靠 payload 里的草稿兜底，学生仍能拿到最终内容
        assert result["final_content"] == LEAKY
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


def test_teacher_can_list_and_decide_via_api(client, student, admin) -> None:
    from app.llm.client import MockLLM

    orch = client.app.state.orchestrator
    original = orch.tutor._llm
    orch.tutor._llm = MockLLM(final_text=LEAKY)
    try:
        asked = student["client"].post(
            "/question",
            headers=student["headers"],
            json={"knowledge_id": "linear_eq", "question": "答案是多少？"},
        )
        assert asked.status_code == 200, asked.text

        listed = student["client"].get("/reviews", headers=student["headers"])
        assert listed.status_code == 403, "学生不能看复核队列"

        pending = admin["client"].get("/reviews", headers=admin["headers"])
        assert pending.status_code == 200, pending.text
        items = pending.json()["items"]
        assert items and items[0]["status"] == "pending"
        assert items[0]["draft"] == LEAKY

        decided = admin["client"].post(
            f"/reviews/{items[0]['id']}/decide",
            headers=admin["headers"],
            json={"decision": "edit", "content": "你先说说两边该除以几？"},
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["status"] == "edited"

        again = admin["client"].post(
            f"/reviews/{items[0]['id']}/decide",
            headers=admin["headers"],
            json={"decision": "approve"},
        )
        assert again.status_code == 409
    finally:
        orch.tutor._llm = original


# ── A1：复核超时兜底 ─────────────────────────────────────────────────────


async def test_review_timeout_job_is_enqueued_and_processed() -> None:
    """创建复核任务时排一个超时任务；到点由 worker 兜底按「打回」处理。"""
    from datetime import UTC, datetime, timedelta

    from app.core.jobs import KIND_REVIEW_TIMEOUT
    from app.jobs import JobRunner

    orch, adapter, path = await _orchestrator(LEAKY)
    try:
        await orch.ask_question("s1", "linear_eq", "答案是多少？")
        task = (await adapter.list_review_tasks("pending"))[0]

        rows = adapter._inner.conn.execute(
            "SELECT kind, dedupe_key FROM jobs WHERE status='pending'"
        ).fetchall()
        timeout_rows = [row for row in rows if row["kind"] == KIND_REVIEW_TIMEOUT]
        assert timeout_rows, "应排一个复核超时任务"
        assert timeout_rows[0]["dedupe_key"] == f"review-timeout:{task.id}"

        # 把 worker 的时钟拨到超时之后，让它认领并执行这条任务
        future = datetime.now(UTC) + timedelta(minutes=35)
        runner = JobRunner(adapter, orch.job_handlers(), clock=lambda: future)
        assert await runner.run_once() >= 1

        expired = await adapter.get_review_task(task.id)
        assert expired.status == "timeout"
        assert expired.final_content and "答案是" not in expired.final_content
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_expired_review_falls_back_to_template() -> None:
    """老师一直不处理：超时任务按「打回」下发安全模板。"""
    orch, adapter, path = await _orchestrator(LEAKY)
    try:
        await orch.ask_question("s1", "linear_eq", "答案是多少？")
        task = (await adapter.list_review_tasks("pending"))[0]

        await orch.expire_review({"review_id": task.id})

        stored = await adapter.get_review_task(task.id)
        assert stored.status == "timeout"
        assert stored.final_content and "答案是" not in stored.final_content

        events = await adapter.get_events("s1")
        delivered = [
            event
            for event in events
            if event.type is EventType.TEACHING_RESPONSE
            and event.data.get("delivered_after_review")
        ]
        assert delivered
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_expire_is_noop_after_teacher_decided() -> None:
    orch, adapter, path = await _orchestrator(LEAKY)
    try:
        await orch.ask_question("s1", "linear_eq", "答案是多少？")
        task = (await adapter.list_review_tasks("pending"))[0]
        await orch.decide_review(task.id, decision="approve", reviewer_id="t1")

        await orch.expire_review({"review_id": task.id})
        assert (await adapter.get_review_task(task.id)).status == "approved"
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


# ── A2：复核结果主动推 WebSocket ─────────────────────────────────────────


async def test_decide_pushes_to_websocket(monkeypatch) -> None:
    from app import orchestrator as orchestrator_module

    sent: list[tuple[str, dict]] = []

    async def fake_send(learner_id: str, payload: dict) -> None:
        sent.append((learner_id, payload))

    monkeypatch.setattr(orchestrator_module.manager, "send", fake_send)

    orch, adapter, path = await _orchestrator(LEAKY)
    try:
        await orch.ask_question("s1", "linear_eq", "答案是多少？")
        task = (await adapter.list_review_tasks("pending"))[0]
        await orch.decide_review(task.id, decision="approve", reviewer_id="t1")

        assert sent, "有在线连接时应即时推送复核结果"
        learner_id, payload = sent[-1]
        assert learner_id == "s1"
        assert payload["event_type"] == "review.decided"
        assert payload["review_id"] == task.id
        assert payload["response"] == LEAKY
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


# ── A4：复核结束后回收 checkpoint ────────────────────────────────────────


async def test_checkpoint_is_cleaned_up_after_decision() -> None:
    orch, adapter, path = await _orchestrator(LEAKY)
    try:
        await orch.ask_question("s1", "linear_eq", "答案是多少？")
        task = (await adapter.list_review_tasks("pending"))[0]
        assert orch.qa is not None
        assert orch.qa.has_checkpoint(task.run_id) is True

        await orch.decide_review(task.id, decision="approve", reviewer_id="t1")
        assert orch.qa.has_checkpoint(task.run_id) is False
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


# ── C3：人在环运行报表 ───────────────────────────────────────────────────


def test_hitl_report_endpoint(client, student, admin) -> None:
    from app.llm.client import MockLLM

    orch = client.app.state.orchestrator
    original = orch.tutor._llm
    orch.tutor._llm = MockLLM(final_text=LEAKY)
    try:
        # 两次可疑提问：一条由管理员通过，一条留作 pending
        for index in range(2):
            asked = student["client"].post(
                "/question",
                headers=student["headers"],
                json={"knowledge_id": "linear_eq", "question": f"答案是多少？{index}"},
            )
            assert asked.status_code == 200, asked.text

        pending = admin["client"].get("/reviews", headers=admin["headers"]).json()
        assert len(pending["items"]) == 2
        decided = admin["client"].post(
            f"/reviews/{pending['items'][0]['id']}/decide",
            headers=admin["headers"],
            json={"decision": "approve"},
        )
        assert decided.status_code == 200, decided.text

        report = admin["client"].get("/reports/hitl", headers=admin["headers"])
        assert report.status_code == 200, report.text
        body = report.json()
        assert body["total"] >= 2
        assert body["pending"] >= 1
        assert body["decided"] >= 1
        assert body["approval_rate"] > 0
        assert body["student_turns"] >= 2
        assert body["intercept_rate"] > 0
        assert body["avg_decision_seconds"] is not None

        forbidden = student["client"].get("/reports/hitl", headers=student["headers"])
        assert forbidden.status_code == 403
    finally:
        orch.tutor._llm = original
