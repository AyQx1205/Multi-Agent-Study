"""P3：function calling（工具调用）。

覆盖：工具 schema、三个本地工具的执行结果、客户端的工具循环、
网关不支持 tools 时回退、以及 Tutor 侧落一条 tool.invoked 审计事件。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

import httpx

from app.content import build_junior_math_graph, build_junior_math_questions
from app.core.content import Question
from app.core.events import EventType
from app.llm.client import MockLLM, OpenAICompatibleLLM, ToolCallingUnsupported
from app.llm.tools import ToolRuntime
from app.orchestrator import AgentOrchestrator
from app.store import SqliteStore
from app.store_base import SqliteStoreAdapter


def _temp_db() -> Path:
    fd, raw_path = tempfile.mkstemp(prefix="multiagent-tools-", suffix=".db")
    os.close(fd)
    return Path(raw_path)


def _runtime(store: Any = None, models: dict | None = None) -> ToolRuntime:
    return ToolRuntime(
        graph=build_junior_math_graph(), store=store, learner_models=models or {}
    )


# ── schema 与本地工具 ────────────────────────────────────────────────────


def test_tool_schemas_are_openai_shaped() -> None:
    schemas = _runtime().schemas()
    names = {schema["function"]["name"] for schema in schemas}
    assert names == {"lookup_prerequisites", "find_related_questions", "get_mastery"}
    for schema in schemas:
        assert schema["type"] == "function"
        function = schema["function"]
        assert function["description"]
        assert function["parameters"]["type"] == "object"
        assert function["parameters"]["required"]


async def test_lookup_prerequisites_returns_graph_data() -> None:
    runtime = _runtime()
    raw = await runtime.execute("s1", "lookup_prerequisites", {"knowledge_id": "linear_eq"})
    payload = json.loads(raw)
    assert payload["knowledge_id"] == "linear_eq"
    assert payload["name"]
    ids = {item["id"] for item in payload["prerequisites"]}
    assert "algebraic_add_sub" in ids


async def test_find_related_questions_never_returns_answers() -> None:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        await adapter.seed_questions(build_junior_math_questions()[:2])
        runtime = _runtime(store=adapter)
        raw = await runtime.execute(
            "s1", "find_related_questions", {"knowledge_id": "rational_numbers", "limit": 2}
        )
        payload = json.loads(raw)
        assert payload["questions"]
        for item in payload["questions"]:
            assert set(item) == {"id", "stem", "difficulty"}
            assert "answer" not in item
            assert "explanation" not in item
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_get_mastery_reads_learner_state() -> None:
    from app.core.learner_model import LearnerModel

    model = LearnerModel("s1")
    state = model.update_mastery("linear_eq", True)
    runtime = _runtime(models={"s1": model})
    payload = json.loads(
        await runtime.execute("s1", "get_mastery", {"knowledge_id": "linear_eq"})
    )
    assert payload["attempts"] == 1
    assert payload["mastery"] == round(state.mastery, 4)
    assert payload["level"] == state.level.value


async def test_unknown_tool_returns_error_instead_of_raising() -> None:
    payload = json.loads(await _runtime().execute("s1", "nope", {}))
    assert "error" in payload


async def test_tool_failure_is_reported_to_model_not_raised() -> None:
    class BrokenStore:
        async def list_questions(self, **_kwargs: Any) -> list[Question]:
            raise RuntimeError("db down")

    runtime = _runtime(store=BrokenStore())
    payload = json.loads(
        await runtime.execute("s1", "find_related_questions", {"knowledge_id": "linear_eq"})
    )
    assert "error" in payload and "db down" in payload["error"]


# ── 客户端的工具循环 ──────────────────────────────────────────────────────


def _tool_call_response(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ],
                }
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }


def _text_response(text: str) -> dict[str, Any]:
    return {
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }


async def test_client_runs_tool_loop_then_answers() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            return httpx.Response(200, json=_tool_call_response("get_mastery", {"knowledge_id": "x"}))
        return httpx.Response(200, json=_text_response("你觉得难在哪里？"))

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        llm = OpenAICompatibleLLM(
            base_url="http://stub", api_key="k", model="m", client=client
        )
        executed: list[str] = []

        async def execute(name: str, args: dict[str, Any]) -> str:
            executed.append(name)
            return '{"mastery": 0.4}'

        text, trace = await llm.complete_with_tools(
            "system", "user", tools=_runtime().schemas(), execute=execute
        )

    assert text == "你觉得难在哪里？"
    assert executed == ["get_mastery"]
    assert trace[0]["name"] == "get_mastery"
    # 第二轮请求里应该带上 tool 角色的结果
    assert any(
        message.get("role") == "tool"
        for message in requests[1]["messages"]
    )
    assert requests[0]["tools"]


async def test_client_raises_when_gateway_rejects_tools() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "tools not supported"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        llm = OpenAICompatibleLLM(
            base_url="http://stub", api_key="k", model="m", client=client
        )

        async def execute(name: str, args: dict[str, Any]) -> str:
            return "{}"

        try:
            await llm.complete_with_tools(
                "s", "u", tools=_runtime().schemas(), execute=execute
            )
        except ToolCallingUnsupported:
            pass
        else:  # pragma: no cover
            raise AssertionError("should raise ToolCallingUnsupported")


# ── Tutor 集成 ───────────────────────────────────────────────────────────


async def test_tutor_emits_tool_invoked_event() -> None:
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        await adapter.seed_questions(build_junior_math_questions()[:1])
        llm = MockLLM(
            scripted_tool_calls=[
                [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "lookup_prerequisites",
                            "arguments": json.dumps({"knowledge_id": "linear_eq"}),
                        },
                    }
                ]
            ],
            final_text="你还记得一元一次方程怎么移项吗？",
        )
        orch = AgentOrchestrator(store=adapter, llm=llm)
        events = await orch.ask_question("s1", "linear_eq", "我不会这个")

        kinds = [e.type for e in events]
        assert EventType.TOOL_INVOKED in kinds
        tool_event = next(e for e in events if e.type is EventType.TOOL_INVOKED)
        assert tool_event.data["calls"][0]["name"] == "lookup_prerequisites"

        answer = next(
            e
            for e in events
            if e.type is EventType.TEACHING_RESPONSE
            and e.data.get("response") == "你还记得一元一次方程怎么移项吗？"
        )
        assert answer
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


async def test_tutor_falls_back_when_tools_fail() -> None:
    """工具链路异常时要退回普通补全，不能把整轮回答变成模板。"""
    path = _temp_db()
    adapter = SqliteStoreAdapter(SqliteStore(path))
    try:
        await adapter.seed_questions(build_junior_math_questions()[:1])

        class BrokenToolLLM(MockLLM):
            async def complete_with_tools(self, *args: Any, **kwargs: Any):
                raise RuntimeError("gateway exploded")

        llm = BrokenToolLLM(final_text="你先说说自己卡在哪一步？")
        orch = AgentOrchestrator(store=adapter, llm=llm)
        events = await orch.ask_question("s1", "linear_eq", "不会")

        assert EventType.TOOL_INVOKED not in [e.type for e in events]
        responses = [
            e.data.get("response")
            for e in events
            if e.type is EventType.TEACHING_RESPONSE
        ]
        assert "你先说说自己卡在哪一步？" in responses
    finally:
        await adapter.close()
        path.unlink(missing_ok=True)


def test_tools_can_be_disabled_by_config() -> None:
    from app.config import Settings

    orch = AgentOrchestrator(settings=Settings(llm_tools_enabled=False))
    assert orch.tools is None
