"""P2：Agent 状态持久化 + 多轮对话。

要验证的是「重启之后行为不退化」：
- 提示阶梯（Hint）与连错计数（Tutor）不因进程重启而归零；
- 快照缺失时能从事件日志重建；
- 提问链路把历史对话带进 prompt，并把这一轮写进 conversations 表。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from app.agents.engagement import LearnerEngagement
from app.core.content import Question, QuestionType
from app.core.events import EventType
from app.llm.client import MockLLM
from app.orchestrator import AgentOrchestrator
from app.store import SqliteStore
from app.store_base import SqliteStoreAdapter

WRONG = "999"
RIGHT = "2"


def _temp_db() -> Path:
    fd, raw_path = tempfile.mkstemp(prefix="multiagent-state-", suffix=".db")
    os.close(fd)
    return Path(raw_path)


async def _seed(adapter: SqliteStoreAdapter) -> None:
    await adapter.seed_questions(
        [
            Question(
                id="q-state-1",
                knowledge_id="linear_eq",
                grade=7,
                type=QuestionType.FILL,
                stem="2x=4，x=?",
                answer=RIGHT,
                accepted=["x=2"],
                explanation="两边除以 2。",
            )
        ]
    )


def _hint_levels(events) -> list[int]:
    return [
        e.data.get("hint_level")
        for e in events
        if e.type is EventType.HINT_RESPONSE
    ]


async def test_agent_state_is_saved_with_submission() -> None:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        await _seed(adapter)
        orch = AgentOrchestrator(store=adapter)
        await orch.submit_question("s1", "q-state-1", WRONG, idempotency_key="k1")

        states = await adapter.load_agent_states("s1")
        assert "TutorAgent" in states
        assert states["TutorAgent"]["attempts"] == {"linear_eq": 1}
        assert "EngagementAgent" in states
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_hint_ladder_survives_restart() -> None:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        await _seed(adapter)
        first = AgentOrchestrator(store=adapter)
        events = []
        for index in range(3):
            outcome = await first.submit_question(
                "s1", "q-state-1", WRONG, idempotency_key=f"before-{index}"
            )
            events.extend(outcome.events)
        # 连错三次：第 2、3 次各给一次提示，阶梯计数=2
        assert _hint_levels(events) == [1, 1]

        # 模拟进程重启：全新的 orchestrator，内存里什么都没有
        second = AgentOrchestrator(store=adapter)
        outcome = await second.submit_question(
            "s1", "q-state-1", WRONG, idempotency_key="after-1"
        )
        # 如果状态没恢复，这里会重新从第 1 级开始；恢复后应升到第 2 级
        assert _hint_levels(outcome.events) == [2]
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_agent_state_can_be_rebuilt_from_events() -> None:
    """快照丢了也不能退化成「从零开始」：用 events 重放兜底。"""
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        await _seed(adapter)
        first = AgentOrchestrator(store=adapter)
        for index in range(3):
            await first.submit_question(
                "s1", "q-state-1", WRONG, idempotency_key=f"rebuild-{index}"
            )

        # 手动清掉快照，只剩事件日志
        store = adapter._inner
        store.conn.execute("DELETE FROM agent_states")
        store.conn.commit()

        second = AgentOrchestrator(store=adapter)
        outcome = await second.submit_question(
            "s1", "q-state-1", WRONG, idempotency_key="rebuild-after"
        )
        assert _hint_levels(outcome.events) == [2]
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_conversation_history_is_used_and_persisted() -> None:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        await _seed(adapter)
        llm = MockLLM()
        orch = AgentOrchestrator(store=adapter, llm=llm)

        await orch.ask_question("s1", "linear_eq", "为什么两边要同时除以 2？")
        first_prompt = llm.calls[-1][1]
        assert "<history>" not in first_prompt, "第一轮不该有历史"

        await orch.ask_question("s1", "linear_eq", "那除以 -2 呢？")
        second_prompt = llm.calls[-1][1]
        assert "<history>" in second_prompt
        assert "为什么两边要同时除以 2" in second_prompt

        turns = await adapter.list_conversations("s1", limit=10)
        assert [t["role"] for t in turns] == ["student", "tutor", "student", "tutor"]
        assert turns[0]["content"] == "为什么两边要同时除以 2？"
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_engagement_state_roundtrip() -> None:
    eng = LearnerEngagement("s1")
    eng.recent_results = [True, False, True]
    eng.consecutive_correct = 1
    eng.total_interactions = 3

    payload = eng.to_payload()
    assert payload["recent_results"] == [True, False, True]

    restored = LearnerEngagement("s1")
    restored.from_payload(payload)
    assert restored.recent_results == [True, False, True]
    assert restored.total_interactions == 3
    assert restored.state is eng.state


def test_conversations_endpoint_returns_turns(student) -> None:
    client = student["client"]
    student["headers"]
    response = client.post(
        "/question",
        headers=student["headers"],
        json={"knowledge_id": "linear_eq", "question": "第一步先做什么？"},
    )
    assert response.status_code == 200, response.text

    body = client.get(
        f"/conversations/{student['id']}", headers=student["headers"]
    ).json()
    assert body["count"] >= 2
    roles = [item["role"] for item in body["items"]]
    assert "student" in roles and "tutor" in roles
