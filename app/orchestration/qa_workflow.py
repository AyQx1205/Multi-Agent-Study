"""答疑的多阶段工作流（LangGraph）。

    START → draft → guard ─┬─ 通过 ──────────────────→ deliver → END
                           └─ 需复核 → human_review(interrupt) → deliver

`human_review` 节点里调用 LangGraph 的 `interrupt()`：图会在这里**挂起**，
状态由 checkpointer 保存；老师在 API 上做出决定后，用 `Command(resume=...)`
从断点继续，最终由 `deliver` 节点给出真正发给学生的内容。

这是"人在环"的核心：模型输出不被直接信任，疑似泄题/多问/超长的回答
必须经过人工确认或改写才能到达学生。
"""

from __future__ import annotations

import logging
from typing import Any, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from app.llm.client import guard_response

logger = logging.getLogger(__name__)

# 打回时给学生的话（仍然是一个问句，符合苏格拉底式约束）
REJECT_TEMPLATE = "这个问题我先记下来。你先说说，自己已经想到哪一步了？"


class QAState(TypedDict, total=False):
    learner_id: str
    knowledge_id: str
    question: str
    history: list[dict[str, Any]]
    retrieved: list[dict[str, Any]]
    correlation_id: str
    allow_review: bool
    draft: str
    guard_ok: bool
    guard_reason: str
    decision: dict[str, Any]
    final_text: str
    reviewed: bool


class QAWorkflow:
    """把 Tutor 的答疑过程表达成显式状态图。"""

    def __init__(self, tutor: Any, *, checkpointer: Any = None) -> None:
        self._tutor = tutor
        # 进程内 checkpointer：单实例演示足够；多实例/跨重启需要换成
        # langgraph-checkpoint-postgres（任务本身已经落 review_tasks，不会丢人）。
        self._checkpointer = checkpointer or InMemorySaver()
        self.graph = self._build().compile(checkpointer=self._checkpointer)

    # ── 图定义 ──
    def _build(self) -> StateGraph:
        graph = StateGraph(QAState)
        graph.add_node("draft", self._draft)
        graph.add_node("guard", self._guard)
        graph.add_node("human_review", self._human_review)
        graph.add_node("deliver", self._deliver)
        graph.add_edge(START, "draft")
        graph.add_edge("draft", "guard")
        graph.add_conditional_edges(
            "guard", self._route, {"review": "human_review", "ok": "deliver"}
        )
        graph.add_edge("human_review", "deliver")
        graph.add_edge("deliver", END)
        return graph

    # ── 节点 ──
    async def _draft(self, state: QAState) -> dict[str, Any]:
        text = await self._tutor.draft_answer(
            learner_id=state["learner_id"],
            knowledge_id=state.get("knowledge_id", "general"),
            question=state.get("question", ""),
            history=state.get("history"),
            retrieved=state.get("retrieved"),
            correlation_id=state.get("correlation_id"),
        )
        return {"draft": text}

    async def _guard(self, state: QAState) -> dict[str, Any]:
        ok, reason = guard_response(state.get("draft", ""))
        return {"guard_ok": ok, "guard_reason": reason}

    @staticmethod
    def _route(state: QAState) -> str:
        if state.get("guard_ok"):
            return "ok"
        if not state.get("allow_review", True):
            # 没开人工复核：直接走安全模板，不能让可疑内容流出去
            return "ok"
        return "review"

    async def _human_review(self, state: QAState) -> dict[str, Any]:
        # 这一行会让整张图挂起，直到有人用 Command(resume=...) 唤醒
        decision = interrupt(
            {
                "draft": state.get("draft", ""),
                "reason": state.get("guard_reason", ""),
                "question": state.get("question", ""),
                "knowledge_id": state.get("knowledge_id", ""),
            }
        )
        return {"decision": decision if isinstance(decision, dict) else {}}

    async def _deliver(self, state: QAState) -> dict[str, Any]:
        draft = state.get("draft", "")
        if state.get("guard_ok"):
            return {"final_text": draft, "reviewed": False}

        decision = state.get("decision") or {}
        verdict = str(decision.get("decision") or "reject")
        content = decision.get("content")
        if verdict in {"approve", "edit"}:
            final = content or draft
        else:
            final = content or REJECT_TEMPLATE
        return {"final_text": final, "reviewed": True}

    # ── 对外接口 ──
    async def run(
        self, state: QAState, thread_id: str
    ) -> tuple[QAState, Any]:
        """跑到挂起或结束；返回 (最终状态, interrupt 载荷)。"""
        config = {"configurable": {"thread_id": thread_id}}
        result: QAState = await self.graph.ainvoke(state, config)  # type: ignore[assignment]
        return result, result.get("__interrupt__")

    async def resume(self, thread_id: str, decision: dict[str, Any]) -> QAState:
        """老师决策后从断点继续。"""
        config = {"configurable": {"thread_id": thread_id}}
        return await self.graph.ainvoke(  # type: ignore[return-value]
            Command(resume=decision), config
        )

    def has_checkpoint(self, thread_id: str) -> bool:
        config = {"configurable": {"thread_id": thread_id}}
        try:
            snapshot = self.graph.get_state(config)
        except Exception:  # pragma: no cover - checkpointer 内部异常
            return False
        return bool(getattr(snapshot, "values", None))

    async def cleanup(self, thread_id: str) -> None:
        """流程结束后回收该 thread 的 checkpoint。

        `InMemorySaver` 不删就永远占着内存；换成 Postgres 时这样也能及时清理
        （checkpoint 只对"挂起中"的流程有意义）。
        """
        deleter = getattr(self._checkpointer, "adelete_thread", None)
        if deleter is None:
            return
        try:
            await deleter(thread_id)
        except Exception:  # pragma: no cover - 不同版本 saver 的差异
            logger.debug("delete checkpoint failed for %s", thread_id, exc_info=True)
