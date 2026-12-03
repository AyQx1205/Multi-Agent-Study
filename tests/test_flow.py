from __future__ import annotations

from app.core.events import Event, EventType


async def test_one_submission_one_correlation_id(submit) -> None:
    events = await submit("s1", "arithmetic", True)
    assert len(events) >= 3
    assert len({e.correlation_id for e in events}) == 1


async def test_flow_reaches_teaching_response(submit) -> None:
    events = await submit("s1", "arithmetic", True)
    responses = [e for e in events if e.type is EventType.TEACHING_RESPONSE]
    assert responses and responses[-1].data["response"]


async def test_progress_reflects_attempts(orch, submit) -> None:
    await submit("s1", "arithmetic", True)
    await submit("s1", "fractions", False)
    progress = orch.get_learner_progress("s1")
    assert progress["progress"]["total_attempts"] == 2
    assert progress["progress"]["total_correct"] == 1


async def test_unknown_learner_progress(orch) -> None:
    assert orch.get_learner_progress("nobody")["status"] == "no_data"


async def test_question_flow_returns_teaching_answer(orch) -> None:
    """默认走 LangGraph 工作流：学生提问应拿到一条 teaching_response。"""
    events = await orch.ask_question("s1", "arithmetic", "这一步为什么？")
    responses = [e for e in events if e.type is EventType.TEACHING_RESPONSE]
    assert responses and responses[0].data["response"]


async def test_event_bus_backend_still_emits_assessment_context(make_orch) -> None:
    """关掉工作流时退回事件总线：assessment.complete 仍然带 student_question 上下文。"""
    from app.config import Settings

    orch = make_orch(settings=Settings(langgraph_enabled=False))
    events = await orch.ask_question("s1", "arithmetic", "这一步为什么？")
    complete = [e for e in events if e.type is EventType.ASSESSMENT_COMPLETE]
    assert complete and complete[0].data["context"] == "student_question"


async def test_event_history_tracks_chain(orch, submit) -> None:
    await submit("s1", "arithmetic", True)
    history: list[Event] = orch.event_bus.get_history(learner_id="s1", limit=100)
    assert any(e.type is EventType.MASTERY_UPDATED for e in history)
    assert any(e.type is EventType.REVIEW_SCHEDULED for e in history)
