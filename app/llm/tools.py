"""给 LLM 用的工具（function calling）。

三个工具都是**本地只读查询**，不调外部 API：
- `lookup_prerequisites`：知识图谱里的前置知识点
- `find_related_questions`：同知识点的其它题目（**只返回题干，绝不返回答案**）
- `get_mastery`：当前学习者在某个知识点上的掌握度

为什么要工具而不是把这些塞进 prompt：
1. 题目有 180 道、知识点 60 个，全塞进去既贵又容易让模型跑偏；
2. 让模型自己决定"我现在需要查前置知识"比每次灌一遍更省 token；
3. 工具结果是**结构化事实**，可审计——每次调用都会落一条 `tool.invoked` 事件。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.core.knowledge_graph import KnowledgeGraph
from app.core.learner_model import LearnerModel

logger = logging.getLogger(__name__)

MAX_TOOL_RESULT_CHARS = 800


@dataclass
class ToolRuntime:
    """工具执行器：持有图谱 / 存储 / 学习者模型，供 Agent 调用。"""

    graph: KnowledgeGraph
    store: Any = None
    learner_models: dict[str, LearnerModel] | None = None

    # ── JSON Schema（OpenAI tools 格式） ──
    def schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "lookup_prerequisites",
                    "description": "查询某个知识点的前置知识点名称。学生卡住时可用它判断该先补哪里。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "knowledge_id": {"type": "string", "description": "知识点 id，例如 linear_eq"}
                        },
                        "required": ["knowledge_id"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "find_related_questions",
                    "description": "列出同一知识点下的其它题目题干（不含答案），用于举例或换角度提问。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "knowledge_id": {"type": "string"},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 5},
                        },
                        "required": ["knowledge_id"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_mastery",
                    "description": "查询当前学习者在某知识点上的掌握度（0~1）、等级与作答次数。",
                    "parameters": {
                        "type": "object",
                        "properties": {"knowledge_id": {"type": "string"}},
                        "required": ["knowledge_id"],
                    },
                },
            },
        ]

    async def execute(self, learner_id: str, name: str, arguments: dict[str, Any]) -> str:
        handler: Callable[[str, dict[str, Any]], Awaitable[str]] | None = {
            "lookup_prerequisites": self._lookup_prerequisites,
            "find_related_questions": self._find_related_questions,
            "get_mastery": self._get_mastery,
        }.get(name)
        if handler is None:
            return json.dumps({"error": f"unknown tool: {name}"}, ensure_ascii=False)
        try:
            result = await handler(learner_id, arguments or {})
        except Exception as exc:  # 工具出错要回给模型，而不是把整轮对话打断
            logger.warning("tool %s failed: %s", name, exc, exc_info=True)
            return json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
        return result[:MAX_TOOL_RESULT_CHARS]

    # ── 具体实现 ──
    async def _lookup_prerequisites(self, learner_id: str, args: dict[str, Any]) -> str:
        knowledge_id = str(args.get("knowledge_id") or "")
        if not knowledge_id:
            return json.dumps({"error": "knowledge_id required"}, ensure_ascii=False)
        node = self.graph.nodes.get(knowledge_id)
        if node is None:
            return json.dumps({"error": f"unknown knowledge_id: {knowledge_id}"}, ensure_ascii=False)
        prerequisites = [
            {
                "id": pre,
                "name": self.graph.nodes[pre].name if pre in self.graph.nodes else pre,
            }
            for pre in self.graph.get_prerequisites(knowledge_id)
        ]
        return json.dumps(
            {"knowledge_id": knowledge_id, "name": node.name, "prerequisites": prerequisites},
            ensure_ascii=False,
        )

    async def _find_related_questions(self, learner_id: str, args: dict[str, Any]) -> str:
        knowledge_id = str(args.get("knowledge_id") or "")
        if not knowledge_id:
            return json.dumps({"error": "knowledge_id required"}, ensure_ascii=False)
        if self.store is None:
            return json.dumps({"questions": []}, ensure_ascii=False)
        try:
            limit = int(args.get("limit", 3))
        except (TypeError, ValueError):
            limit = 3
        limit = max(1, min(5, limit))
        questions = await self.store.list_questions(knowledge_id=knowledge_id, limit=limit)
        return json.dumps(
            {
                "knowledge_id": knowledge_id,
                # 只给题干：给答案等于直接把答案泄给学生
                "questions": [{"id": q.id, "stem": q.stem, "difficulty": q.difficulty} for q in questions],
            },
            ensure_ascii=False,
        )

    async def _get_mastery(self, learner_id: str, args: dict[str, Any]) -> str:
        knowledge_id = str(args.get("knowledge_id") or "")
        if not knowledge_id:
            return json.dumps({"error": "knowledge_id required"}, ensure_ascii=False)
        model = (self.learner_models or {}).get(learner_id)
        if model is None:
            return json.dumps(
                {"knowledge_id": knowledge_id, "mastery": None, "level": "unknown"},
                ensure_ascii=False,
            )
        state = model.peek_state(knowledge_id)
        if state is None:
            return json.dumps(
                {"knowledge_id": knowledge_id, "mastery": None, "level": "not_started"},
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "knowledge_id": knowledge_id,
                "mastery": round(state.mastery, 4),
                "level": state.level.value,
                "attempts": state.attempts,
            },
            ensure_ascii=False,
        )
