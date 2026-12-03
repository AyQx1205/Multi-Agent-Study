"""checkpointer 装配的测试：默认内存、缺 DSN 降级、Postgres 跨实例可恢复。

Postgres 用例在 Windows 上跳过：psycopg 的异步连接不支持 ProactorEventLoop。
（应用在 `LANGGRAPH_CHECKPOINTER=postgres` 时会主动切到 Selector，但 pytest
的循环由插件创建，不适合全局改策略；这条用例在 Linux CI 上跑。）
"""

from __future__ import annotations

import asyncio
import os

import pytest

from app.config import Settings
from app.orchestration.checkpoint import MEMORY, POSTGRES, open_checkpointer
from app.orchestration.qa_workflow import QAWorkflow

DSN = os.getenv("TEST_DATABASE_URL")
LEAKY = "答案是 7，所以 x = 7。"


class _FakeTutor:
    def __init__(self, text: str) -> None:
        self.text = text

    async def draft_answer(self, **_kwargs):
        return self.text


async def test_default_checkpointer_is_memory() -> None:
    saver, closer, mode = await open_checkpointer(Settings())
    assert mode == MEMORY
    assert saver.__class__.__name__ == "InMemorySaver"
    assert closer is None


async def test_missing_dsn_falls_back_to_memory() -> None:
    settings = Settings(langgraph_checkpointer=POSTGRES, database_url="")
    saver, closer, mode = await open_checkpointer(settings)
    assert mode == MEMORY
    assert closer is None


@pytest.mark.skipif(not DSN, reason="需要 TEST_DATABASE_URL")
def test_postgres_checkpointer_survives_new_instance() -> None:
    """挂起后用**全新的 saver/图**恢复：证明 checkpoint 真的落在数据库里。

    用 `asyncio.run(loop_factory=SelectorEventLoop)` 单开一个循环：
    psycopg 的异步连接不支持 Windows 默认的 ProactorEventLoop，而这样既能在
    Windows 上验证，又不用改全局事件循环策略。
    """

    async def scenario() -> None:
        thread_id = f"pg-ckpt-{os.urandom(4).hex()}"
        settings = Settings(
            langgraph_checkpointer=POSTGRES, langgraph_checkpointer_dsn=DSN
        )

        saver, closer, mode = await open_checkpointer(settings)
        assert mode == POSTGRES
        assert closer is not None

        workflow = QAWorkflow(_FakeTutor(LEAKY), checkpointer=saver)
        _state, interrupts = await workflow.run(
            {"learner_id": "s1", "knowledge_id": "linear_eq", "question": "答案？"},
            thread_id,
        )
        assert interrupts
        # 模拟进程退出：关掉连接池
        await closer()

        # 全新实例，只有数据库是共享的
        saver2, closer2, mode2 = await open_checkpointer(settings)
        assert mode2 == POSTGRES
        try:
            workflow2 = QAWorkflow(_FakeTutor(LEAKY), checkpointer=saver2)
            resumed = await workflow2.resume(
                thread_id, {"decision": "edit", "content": "你先自己算一遍？"}
            )
            assert resumed["final_text"] == "你先自己算一遍？"
            assert resumed["reviewed"] is True
        finally:
            await closer2()

        # 清理这条 thread 的 checkpoint（CI 用的是共享测试库）
        import asyncpg

        conn = await asyncpg.connect(DSN)
        try:
            for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                try:
                    await conn.execute(f"DELETE FROM {table} WHERE thread_id=$1", thread_id)
                except Exception:  # pragma: no cover - 表不存在时忽略
                    pass
        finally:
            await conn.close()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


async def test_tool_less_workflow_still_works() -> None:
    """没有 tutor 依赖也能跑（防御性：节点里只用到 draft_answer）。"""
    workflow = QAWorkflow(_FakeTutor("你觉得这道题的关键条件是什么？"))
    state, interrupts = await workflow.run({"learner_id": "s1", "question": "q"}, "t-plain")
    assert not interrupts
    assert state["final_text"].endswith("？")
    assert not asyncio.iscoroutine(state["final_text"])
