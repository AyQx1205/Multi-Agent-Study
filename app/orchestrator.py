from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.agents import AssessmentAgent, CurriculumAgent, EngagementAgent, HintAgent, TutorAgent
from app.config import Settings, get_settings
from app.core.cache import BoundedCache, LockCache
from app.core.content import Attempt, Question
from app.core.errors import (
    QuestionNotFoundError,
    ReviewAlreadyDecidedError,
    ReviewNotFoundError,
)
from app.core.events import Event, EventBus, EventType
from app.core.grading import grade_answer, normalize_answer
from app.core.jobs import (
    KIND_DUE_REVIEW,
    KIND_LLM_ENRICHMENT,
    KIND_REVIEW_TIMEOUT,
    JobRecord,
)
from app.core.knowledge_graph import KnowledgeGraph, build_sample_math_graph
from app.core.learner_model import LearnerModel
from app.core.reviews import PENDING, ReviewTask
from app.core.spaced_repetition import ReviewItem
from app.core.timeutil import utcnow
from app.llm.client import LLMClient
from app.llm.tools import ToolRuntime
from app.metrics import metrics
from app.orchestration.qa_workflow import REJECT_TEMPLATE, QAWorkflow
from app.store_base import Store
from app.ws_manager import manager

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubmissionOutcome:
    """一次答题提交的完整结果。

    除了事件链和 attempt，还带出「这道题答过几次」「是否计入掌握度」
    「是否可以把答案告诉学生」——这三件事决定了教学反馈是否可信。
    """

    events: list[Event]
    attempt: Attempt
    replayed: bool
    attempts_for_question: int
    counts_toward_mastery: bool
    reveal_answer: bool
    # 揭示时才填；由事务里那份 Question 直接带出，避免提交后再查一次库。
    revealed_answer: str | None = None
    revealed_explanation: str = ""


class AgentOrchestrator:
    def __init__(
        self,
        llm: LLMClient | None = None,
        clock: Callable[[],datetime] | None = None,
        settings: Settings | None = None,
        store: Store | None = None,
        graph: KnowledgeGraph | None = None,
        rag_index: Any = None,
        checkpointer: Any = None,
    ) -> None:
        """graph 不传时使用 20 节点样例图（主要给单元测试）；
        正式应用在 lifespan 里传入 `build_junior_math_graph()`。"""
        self.settings = settings or get_settings()
        self.store = store
        # RAG 检索器（Bm25Index）；不传就表示不启用
        self.rag = rag_index if self.settings.rag_enabled else None
        # 有界：长期运行不会因为「每个学生一份模型 / 一把锁」而无限涨内存。
        # 冷数据被淘汰后从 store 重新加载即可（数据库才是真相源）。
        self._locks: dict[str, asyncio.Lock] = LockCache(
            self.settings.learner_cache_size, name="learner_locks"
        )
        self.event_bus = EventBus()
        self.learner_models: dict[str,LearnerModel] = BoundedCache(
            self.settings.learner_cache_size, name="learner_models"
        )
        state_size = self.settings.agent_state_cache_size
        # 图谱只建一次：Curriculum 用它排路径，工具用它回答「前置是什么」
        self.knowledge_graph = graph or build_sample_math_graph()
        self.tools = (
            ToolRuntime(
                graph=self.knowledge_graph,
                store=store,
                learner_models=self.learner_models,
            )
            if self.settings.llm_tools_enabled
            else None
        )
        # 提交事务期间，该学习者的事件先留在内存，由事务统一落库。
        self._submission_cid: dict[str, str] = {}
        # 提交期间产生的非本次事件（如 idle watcher），提交后补写。
        self._deferred_events: dict[str, list[Event]] = {}
        if store is not None:
            # 所有事件都落库；append_event 以 event.id 去重
            for event_type in EventType:
                self.event_bus.subscribe(event_type, self._persist_event)
        self.assessment = AssessmentAgent(
            "AssessmentAgent",
            self.event_bus,
            self.learner_models,
            weakness_threshold=self.settings.weakness_threshold,
        )
        self.tutor = TutorAgent(
            "TutorAgent",
            self.event_bus,
            self.learner_models,
            llm=llm,
            hint_after_attempts=self.settings.hint_after_attempts,
            llm_timeout=self.settings.llm_timeout_seconds,
            llm_for_answers=self.settings.tutor_llm_for_answers,
            cache_size=state_size,
            tools=self.tools,
        )
        self.curriculum = CurriculumAgent(
            "CurriculumAgent",
            self.event_bus,
            self.learner_models,
            clock=clock,
            graph=self.knowledge_graph,
            mastery_threshold=self.settings.mastery_threshold,
            cache_size=state_size,
        )
        self.hint = HintAgent(
            "HintAgent", self.event_bus, self.learner_models, cache_size=state_size
        )
        self.engagement = EngagementAgent(
            "EngagementAgent",
            self.event_bus,
            self.learner_models,
            clock=clock,
            session_gap_seconds=self.settings.engagement_session_gap_minutes * 60,
            cache_size=state_size,
        )
        # 答疑链路的多阶段工作流（LangGraph）：draft → guard → [human_review] → deliver
        self.qa: QAWorkflow | None = (
            QAWorkflow(self.tutor, checkpointer=checkpointer)
            if self.settings.langgraph_enabled
            else None
        )

    # ── 持久化：加载 / 保存 / 事件落库 ──
    def _lock(self, learner_id: str) -> asyncio.Lock:
        """单进程内串行化同一 learner；跨进程/多实例由存储层 learner 锁兜底。

        `LockCache` 只淘汰未被持有的锁：事件循环单线程，`_lock()` 返回后会立刻
        进入 `async with`，中间没有让出点，所以不会出现「同一学习者两把锁」。
        """
        return self._locks.setdefault(learner_id, asyncio.Lock())

    async def _publish_and_collect(
        self, event: Event, *, raise_errors: bool = False
    ) -> list[Event]:
        """发布事件并收集这条链路上的全部事件。

        不能用 `get_history(correlation_id=...)`：那是从全局环形缓冲里过滤，
        并发提交多时本次链路可能已经被挤出窗口，响应的 `events` 会缺事件。
        """
        collected: list[Event] = []

        async def collect(inner: Event) -> None:
            collected.append(inner)

        self.event_bus.subscribe_all(collect)
        try:
            await self.event_bus.publish(event, raise_errors=raise_errors)
        finally:
            self.event_bus.unsubscribe_all(collect)
        return collected

    async def _persist_event(self, event: Event) -> None:
        if self.store is None:
            return
        # submit_transaction 会把整条事件链和 attempt/mastery 一起提交，
        # 这里不能再逐条写库，否则会绕过事务边界。
        active_cid = self._submission_cid.get(event.learner_id)
        if active_cid is not None and event.correlation_id == active_cid:
            # 本次提交的事件会随 attempt/mastery 一起原子落库。
            return
        if self._submission_cid:
            # 只要还有提交事务未结束，其他学习者的事件也不能写 SQLite，
            # 否则会和事务内的 adapter 锁互相等待。
            self._deferred_events.setdefault(event.learner_id, []).append(event)
            return
        try:
            await self.store.append_event(event)
        except Exception:
            # 落库失败不能阻断教学流程；记录后继续
            logger.exception("persist event failed: %s", event.id)

    async def _ensure_loaded(self, learner_id: str) -> None:
        if self.store is None or learner_id in self.learner_models:
            return
        model = await self.store.load_model(learner_id)
        if model is not None:
            self.learner_models[learner_id] = model
            logger.info("loaded learner %s from %s", learner_id, self.store.name)
        reviews = await self.store.load_reviews(learner_id)
        self.curriculum.import_reviews(learner_id, reviews)
        await self._restore_agent_state(learner_id)

    def _state_agents(self) -> dict[str, Any]:
        return {
            "TutorAgent": self.tutor,
            "HintAgent": self.hint,
            "EngagementAgent": self.engagement,
        }

    def _snapshot_agent_states(self, learner_id: str) -> dict[str, dict]:
        """当前各 Agent 对该学习者的内部状态（随提交事务一起落库）。"""
        states: dict[str, dict] = {}
        for name, agent in self._state_agents().items():
            payload = agent.export_state(learner_id)
            if payload:
                states[name] = payload
        return states

    async def _restore_agent_state(self, learner_id: str) -> None:
        """恢复 Agent 状态：优先用快照，快照缺失时从事件重放。

        重启进程后如果只靠内存，`Tutor._attempts` 和 `Hint._hint_history` 会归零，
        「连错两次才给提示」就会重新计数——这正是快照 + 事件溯源要解决的问题。
        """
        if self.store is None:
            return
        states = await self.store.load_agent_states(learner_id)
        if states:
            for name, agent in self._state_agents().items():
                payload = states.get(name)
                if payload:
                    agent.import_state(learner_id, payload)
            logger.info("restored agent state for %s (%s)", learner_id, ",".join(states))
            return
        await self._rebuild_agent_state_from_events(learner_id)

    async def _rebuild_agent_state_from_events(self, learner_id: str) -> None:
        if self.store is None:
            return
        events = await self.store.get_events(learner_id, limit=200)
        if not events:
            return
        attempts: dict[str, int] = {}
        hints: dict[str, int] = {}
        for event in events:
            data = event.data or {}
            knowledge_id = data.get("knowledge_id")
            if not knowledge_id:
                continue
            if event.type is EventType.ASSESSMENT_COMPLETE and data.get("is_correct") is not None:
                if data.get("is_correct"):
                    attempts.pop(knowledge_id, None)
                    hints.pop(knowledge_id, None)
                else:
                    attempts[knowledge_id] = attempts.get(knowledge_id, 0) + 1
            elif event.type is EventType.HINT_RESPONSE:
                hints[knowledge_id] = hints.get(knowledge_id, 0) + 1
        if attempts:
            self.tutor.import_state(learner_id, {"attempts": attempts})
        if hints:
            self.hint.import_state(learner_id, {"hints": hints})
        if attempts or hints:
            logger.info(
                "rebuilt agent state from events for %s (attempts=%s hints=%s)",
                learner_id,
                len(attempts),
                len(hints),
            )

    async def ensure_learner(self, learner_id: str) -> None:
        """API 查询进度前从数据库刷新，避免多 worker 下读到旧缓存。"""
        if self.store is None:
            async with self._lock(learner_id):
                await self._ensure_loaded(learner_id)
            return
        async with self._lock(learner_id):
            await self._reload_learner(learner_id)

    def _invalidate_learner(self, learner_id: str) -> None:
        self.learner_models.pop(learner_id, None)
        self.curriculum.import_reviews(learner_id, {})

    async def _reload_learner(self, learner_id: str) -> None:
        if self.store is None:
            return
        model = await self.store.load_model(learner_id)
        if model is None:
            self.learner_models.pop(learner_id, None)
        else:
            self.learner_models[learner_id] = model
        reviews = await self.store.load_reviews(learner_id)
        self.curriculum.import_reviews(learner_id, reviews)
        await self._restore_agent_state(learner_id)

    async def _flush_deferred_events(self) -> None:
        if self.store is None or not self._deferred_events:
            return
        pending = self._deferred_events
        self._deferred_events = {}
        for learner_id, events in pending.items():
            if learner_id in self._submission_cid:
                # 该学习者仍有事务在跑，交给它自己的 finally 补写。
                self._deferred_events.setdefault(learner_id, []).extend(events)
                continue
            for event in events:
                try:
                    await self.store.append_event(event)
                except Exception:
                    logger.exception("persist deferred event failed: %s", event.id)

    async def submit_question(
        self,
        learner_id: str,
        question_id: str,
        answer: str,
        time_spent: float = 0.0,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> SubmissionOutcome:
        """可信答题入口：从题库取题，服务端判分，再走事件链。

        整条链路（attempt + mastery + review + events）在存储层的一个事务里提交，
        并且用 learner 级锁串行化同一学生的并发提交。重复幂等键不会再次计算。

        这里是**唯一**的答题入口：客户端不能自己传 is_correct，也不能走一条
        不带判分/幂等/事务的旁路。
        """
        if self.store is None:
            raise RuntimeError("question submission requires a store")

        question = await self.store.get_question(question_id)
        if question is None:
            raise QuestionNotFoundError(question_id)

        # 事务内不能再调用存储层（SQLite 适配器锁不可重入），所以「这道题此前
        # 答过几次」在拿锁之后、进事务之前读，见下面的 `_lock` 分支。
        attempts_for_question = 1
        counts_toward_mastery = True
        prior_attempts = 0
        reveal_after = max(1, self.settings.answer_reveal_after_attempts)

        # 指纹必须用和判分同一套归一化：否则「x = 4」和「x=4」判分相同、
        # 指纹不同，客户端重试会拿到 409 而不是幂等重放。
        fingerprint = hashlib.sha256(
            f"{question.id}\0{normalize_answer(answer)}".encode()
        ).hexdigest()
        cid = correlation_id or f"c-{uuid.uuid4().hex[:8]}"

        async def build(
            model: LearnerModel, reviews: dict[str, ReviewItem]
        ) -> tuple[Attempt, list[Event]]:
            # 模型和复习状态由存储事务加载；事件先缓冲，提交时统一写库。
            self.learner_models[learner_id] = model
            self.curriculum.import_reviews(learner_id, reviews)
            is_correct = grade_answer(question, answer)
            attempt = Attempt(
                learner_id=learner_id,
                question_id=question.id,
                knowledge_id=question.knowledge_id,
                answer=answer,
                is_correct=is_correct,
                time_spent_seconds=max(0.0, min(float(time_spent), 3600.0)),
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
            )
            self.event_bus.begin_strict(cid)
            try:
                # 用收集器而不是全局历史：全局环形缓冲会把本次链路挤出去。
                events = await self._publish_and_collect(
                    Event(
                        type=EventType.STUDENT_SUBMISSION,
                        source="api",
                        learner_id=learner_id,
                        data={
                            "knowledge_id": question.knowledge_id,
                            "is_correct": is_correct,
                            "time_spent_seconds": attempt.time_spent_seconds,
                            "question_id": question.id,
                            "idempotency_key": idempotency_key,
                            "attempts_for_question": attempts_for_question,
                            "counts_toward_mastery": counts_toward_mastery,
                            # 告诉 Tutor：这条链路在数据库事务里，禁止发起 LLM 调用。
                            "in_submission": True,
                        },
                        correlation_id=cid,
                    ),
                    raise_errors=True,
                )
            finally:
                self.event_bus.end_strict(cid)
            return attempt, events

        try:
            try:
                async with self._lock(learner_id):
                    # 先加载学习者状态（含 Agent 快照/事件重放），否则重启后
                    # Tutor/Hint 的计数会从零开始，「连错两次才提示」就不准了。
                    await self._ensure_loaded(learner_id)
                    # 在锁内统计：锁外读会让并发提交都认为「这是第一次作答」，
                    # 重复作答就会重复计入掌握度。
                    prior_attempts = await self.store.count_question_attempts(
                        learner_id, question.id
                    )
                    attempts_for_question = prior_attempts + 1
                    counts_toward_mastery = prior_attempts == 0
                    # 标记必须在锁内设置：放到锁外会被并发提交互相覆盖，
                    # 导致后者的事件绕过事务直接写库（SQLite 上会死锁）。
                    self._submission_cid[learner_id] = cid
                    try:
                        attempt, events, replayed = await self.store.submit_transaction(
                            learner_id,
                            idempotency_key,
                            fingerprint,
                            build,
                            # 事务性 outbox：任务和 attempt/事件一起提交
                            jobs=self._submission_jobs(learner_id, question.knowledge_id, cid),
                            # Agent 状态快照也在同一个事务里落库
                            snapshot=lambda: self._snapshot_agent_states(learner_id),
                        )
                    finally:
                        self._submission_cid.pop(learner_id, None)
            except BaseException:
                # 事务已回滚；清掉可能被 Agent 改过的内存态，下次从库里重载。
                self._invalidate_learner(learner_id)
                raise
        finally:
            # 必须在 adapter 锁释放后再补写，避免其他学习者的事件死锁。
            await self._flush_deferred_events()

        if replayed:
            # 同一 key 可能由另一个 worker 写入；本进程缓存需要刷新。
            attempts_for_question = max(1, prior_attempts)
            counts_toward_mastery = False
            try:
                async with self._lock(learner_id):
                    await self._reload_learner(learner_id)
            except Exception:
                self._invalidate_learner(learner_id)

        reveal_answer = attempt.is_correct or attempts_for_question >= reveal_after
        metrics.inc("submissions_total", result="replayed" if replayed else "issued")
        metrics.inc("submission_mastery_counted_total", counted=str(counts_toward_mastery))
        return SubmissionOutcome(
            events=events,
            attempt=attempt,
            replayed=replayed,
            attempts_for_question=attempts_for_question,
            counts_toward_mastery=counts_toward_mastery,
            # 答对就揭示；答错则要等尝试次数达到阈值，避免「一次乱答换答案」。
            reveal_answer=reveal_answer,
            revealed_answer=question.answer if reveal_answer else None,
            revealed_explanation=question.explanation if reveal_answer else "",
        )

    def _submission_jobs(
        self, learner_id: str, knowledge_id: str, correlation_id: str
    ) -> list[JobRecord]:
        """构造要随提交事务一起落库的后台任务（事务性 outbox）。"""
        if not self.settings.jobs_enabled or not self.settings.tutor_llm_for_answers:
            return []
        return [
            JobRecord.new(
                KIND_LLM_ENRICHMENT,
                {
                    "learner_id": learner_id,
                    "knowledge_id": knowledge_id,
                    "correlation_id": correlation_id,
                },
                max_attempts=self.settings.job_max_attempts,
                # 同一次提交只补一条讲解
                dedupe_key=f"enrich:{correlation_id}",
            )
        ]

    def job_handlers(self) -> dict[str, Any]:
        """交给 JobRunner 的 handler 表。"""
        return {
            KIND_LLM_ENRICHMENT: self.run_llm_enrichment,
            KIND_DUE_REVIEW: self.notify_due_reviews,
            KIND_REVIEW_TIMEOUT: self.expire_review,
        }

    async def run_llm_enrichment(self, payload: dict[str, Any]) -> None:
        """后台任务：事务提交之后补一条 LLM 讲解。

        异常必须抛出去，worker 才会重试/进死信；不能像以前那样悄悄吞掉。
        """
        learner_id = payload["learner_id"]
        knowledge_id = payload["knowledge_id"]
        correlation_id = payload.get("correlation_id") or ""

        async with self._lock(learner_id):
            await self._ensure_loaded(learner_id)
        model = self.learner_models.get(learner_id)
        if model is None:
            # 学习者根本没有状态（例如被清理过），没有可讲解的内容，视为成功。
            return

        # 幂等：如果这条链路已经补发过讲解（例如上次已经写库、但任务状态没更新），
        # 直接返回，避免重试时给学生发两条重复回答。
        if await self._already_enriched(learner_id, correlation_id):
            logger.info("enrichment already delivered for %s, skip", correlation_id)
            return

        state = model.peek_state(knowledge_id)
        mastery = state.mastery if state is not None else model.bkt.p_init
        level = state.level.value if state is not None else "not_started"
        await self.tutor.enrich_answer(
            learner_id=learner_id,
            knowledge_id=knowledge_id,
            level=level,
            mastery=mastery,
            correlation_id=correlation_id,
        )

    async def _already_enriched(self, learner_id: str, correlation_id: str) -> bool:
        if self.store is None or not correlation_id:
            return False
        try:
            events = await self.store.get_events(learner_id, limit=50)
        except Exception:
            logger.exception("check enrichment idempotency failed")
            return False
        return any(
            event.type is EventType.TEACHING_RESPONSE
            and event.correlation_id == correlation_id
            and event.data.get("enriched")
            for event in events
        )

    async def notify_due_reviews(self, payload: dict[str, Any]) -> None:
        """后台任务：推送「到期复习」提醒（由维护循环按到期项入队）。"""
        learner_id = payload["learner_id"]
        async with self._lock(learner_id):
            await self._ensure_loaded(learner_id)
        if self.learner_models.get(learner_id) is None:
            return

        items = list(self.curriculum.export_reviews(learner_id).values())
        due = self.curriculum.sr.get_due_items(items)
        if not due:
            return

        cid = f"c-{uuid.uuid4().hex[:8]}"
        await self._publish_and_collect(
            Event(
                type=EventType.REVIEW_SCHEDULED,
                source="worker",
                learner_id=learner_id,
                data={
                    "trigger": "scheduled",
                    "due_now": [
                        {
                            "knowledge_id": item.knowledge_id,
                            "overdue_days": round(item.overdue_days(), 1),
                        }
                        for item in due[:5]
                    ],
                },
                correlation_id=cid,
            )
        )

    async def get_questions(
        self,
        knowledge_id: str | None = None,
        grade: int | None = None,
        limit: int = 100,
    ) -> list[Question]:
        if self.store is None:
            return []
        return await self.store.list_questions(knowledge_id, grade, limit)

    async def get_question(self, question_id: str) -> Question | None:
        if self.store is None:
            return None
        return await self.store.get_question(question_id)

    async def get_attempts(self, learner_id: str, limit: int = 50) -> list[Attempt]:
        if self.store is None:
            return []
        return await self.store.list_attempts(learner_id, limit)

    async def _load_history(self, learner_id: str) -> list[dict]:
        if self.store is None:
            return []
        limit = self.settings.conversation_context_messages
        if limit <= 0:
            return []
        try:
            return await self.store.list_conversations(learner_id, limit=limit)
        except Exception:
            logger.exception("load conversation history failed")
            return []

    def retrieve(self, query: str) -> list[dict]:
        """检索题库/知识点作为参考；语料里不含答案与解析。"""
        if self.rag is None or not (query or "").strip():
            return []
        try:
            hits = self.rag.search(
                query,
                k=self.settings.rag_top_k,
                min_score=self.settings.rag_min_score,
            )
        except Exception:
            logger.exception("rag search failed")
            return []
        metrics.inc("rag_queries_total", result="hit" if hits else "empty")
        return [hit.as_citation() for hit in hits]

    async def _persist_turns(
        self,
        learner_id: str,
        user_text: str,
        events: list[Event],
        cid: str,
        asked_at: datetime | None = None,
    ) -> None:
        """把这一轮问答写进对话表；失败只记日志，不影响已经返回的回答。"""
        if self.store is None:
            return
        try:
            # 学生这一问的时间必须早于老师的回答，否则同轮顺序会被 uuid 打乱
            created_at = asked_at or (events[0].timestamp if events else None)
            await self.store.append_conversation(
                learner_id, "student", user_text, cid, created_at
            )
            reply_event = next(
                (
                    e
                    for e in reversed(events)
                    if e.type is EventType.TEACHING_RESPONSE and e.data.get("response")
                ),
                None,
            )
            if reply_event is not None:
                # 用回复事件的时间戳，保证同一轮里「学生 → 老师」顺序稳定
                await self.store.append_conversation(
                    learner_id,
                    "tutor",
                    str(reply_event.data.get("response")),
                    cid,
                    reply_event.timestamp,
                )
        except Exception:
            logger.exception("persist conversation turns failed")

    # ── 多阶段工作流（LangGraph）+ 人在环 ──
    @staticmethod
    def _citations(retrieved: list[dict]) -> list[dict]:
        return [
            {
                "id": item.get("id"),
                "kind": item.get("kind"),
                "knowledge_id": item.get("knowledge_id"),
                "title": item.get("title"),
                "score": item.get("score"),
                "text": str(item.get("text", ""))[:80],
            }
            for item in (retrieved or [])[:3]
        ]

    async def _qa_answer(
        self,
        *,
        learner_id: str,
        knowledge_id: str,
        question: str,
        history: list[dict],
        retrieved: list[dict],
        cid: str,
    ) -> list[Event]:
        """用 LangGraph 跑一次答疑；可疑回答会挂起等人复核。"""
        assert self.qa is not None
        collected: list[Event] = []

        async def collect(inner: Event) -> None:
            collected.append(inner)

        self.event_bus.subscribe_all(collect)
        try:
            thread_id = f"{learner_id}:{cid}"
            allow_review = bool(self.settings.human_review_enabled and self.store is not None)
            state, interrupts = await self.qa.run(
                {
                    "learner_id": learner_id,
                    "knowledge_id": knowledge_id,
                    "question": question,
                    "history": history,
                    "retrieved": retrieved,
                    "correlation_id": cid,
                    "allow_review": allow_review,
                },
                thread_id,
            )
            citations = self._citations(retrieved)

            if interrupts:
                reason = str(state.get("guard_reason", ""))
                task = ReviewTask.new(
                    run_id=thread_id,
                    learner_id=learner_id,
                    payload={
                        "question": question,
                        "knowledge_id": knowledge_id,
                        "correlation_id": cid,
                        "draft": state.get("draft", ""),
                        "reason": reason,
                        "citations": citations,
                    },
                )
                assert self.store is not None
                await self.store.create_review_task(task)
                # 超时兜底：老师一直不处理时，按「打回」下发安全模板，学生不会干等
                if self.settings.jobs_enabled and self.settings.review_timeout_minutes > 0:
                    timeout_at = utcnow() + timedelta(
                        minutes=self.settings.review_timeout_minutes
                    )
                    await self.store.enqueue_jobs(
                        [
                            JobRecord.new(
                                KIND_REVIEW_TIMEOUT,
                                {"review_id": task.id},
                                run_after=timeout_at,
                                max_attempts=1,
                                dedupe_key=f"review-timeout:{task.id}",
                            )
                        ]
                    )
                metrics.inc("reviews_requested_total")
                await self._publish_and_collect(
                    Event(
                        type=EventType.REVIEW_REQUESTED,
                        source="workflow",
                        learner_id=learner_id,
                        data={
                            "review_id": task.id,
                            "reason": reason,
                            "knowledge_id": knowledge_id,
                        },
                        correlation_id=cid,
                    )
                )
                await self._publish_and_collect(
                    Event(
                        type=EventType.TEACHING_RESPONSE,
                        source=self.tutor.name,
                        learner_id=learner_id,
                        data={
                            "knowledge_id": knowledge_id,
                            # 不把可疑草稿发给学生，只给占位
                            "response": "这个回答我先请老师确认一下，马上回来。",
                            "teaching_style": "pending_review",
                            "pending_review": True,
                            "review_id": task.id,
                            "citations": citations,
                        },
                        correlation_id=cid,
                    )
                )
            else:
                await self._publish_and_collect(
                    Event(
                        type=EventType.TEACHING_RESPONSE,
                        source=self.tutor.name,
                        learner_id=learner_id,
                        data={
                            "knowledge_id": knowledge_id,
                            "response": state.get("final_text", ""),
                            "teaching_style": "socratic",
                            "reviewed": bool(state.get("reviewed")),
                            "citations": citations,
                        },
                        correlation_id=cid,
                    )
                )
        finally:
            self.event_bus.unsubscribe_all(collect)
        return collected

    async def _answer(
        self, learner_id: str, knowledge_id: str, question: str, *, channel: str
    ) -> list[Event]:
        asked_at = utcnow()
        async with self._lock(learner_id):
            await self._ensure_loaded(learner_id)
        history = await self._load_history(learner_id)
        retrieved = self.retrieve(question)
        cid = f"c-{uuid.uuid4().hex[:8]}"

        if self.qa is not None:
            events = await self._qa_answer(
                learner_id=learner_id,
                knowledge_id=knowledge_id,
                question=question,
                history=history,
                retrieved=retrieved,
                cid=cid,
            )
        else:
            event_type = (
                EventType.STUDENT_QUESTION if channel == "question" else EventType.STUDENT_MESSAGE
            )
            payload_key = "question" if channel == "question" else "message"
            events = await self._publish_and_collect(
                Event(
                    type=event_type,
                    source="api",
                    learner_id=learner_id,
                    data={
                        payload_key: question,
                        "knowledge_id": knowledge_id,
                        "history": history,
                        "retrieved": retrieved,
                    },
                    correlation_id=cid,
                )
            )
        await self._persist_turns(learner_id, question, events, cid, asked_at)
        return events

    async def ask_question(self,learner_id: str,knowledge_id: str,question: str) -> list[Event]:
        return await self._answer(learner_id, knowledge_id, question, channel="question")

    async def send_message(self,learner_id: str,message: str,knowledge_id: str = "general") -> list[Event]:
        return await self._answer(learner_id, knowledge_id, message, channel="message")

    async def list_reviews(
        self, status: str | None = PENDING, limit: int = 50, learner_ids: list[str] | None = None
    ) -> list[ReviewTask]:
        if self.store is None:
            return []
        return await self.store.list_review_tasks(status, limit, learner_ids)

    async def get_review(self, task_id: str) -> ReviewTask | None:
        if self.store is None:
            return None
        return await self.store.get_review_task(task_id)

    async def decide_review(
        self,
        task_id: str,
        *,
        decision: str,
        content: str | None = None,
        reviewer_id: str | None = None,
    ) -> dict[str, Any]:
        """老师做出决定：从图断点恢复（或按落库草稿兜底），并推给前端。

        `decision`: approve | edit | reject
        """
        if self.store is None:
            raise ReviewNotFoundError(task_id)
        task = await self.store.get_review_task(task_id)
        if task is None:
            raise ReviewNotFoundError(task_id)
        if not task.is_pending:
            raise ReviewAlreadyDecidedError(task_id)

        verdict = decision if decision in {"approve", "edit", "reject"} else "reject"
        return await self._finish_review(
            task,
            verdict=verdict,
            content=content,
            reviewer_id=reviewer_id,
            status={"approve": "approved", "edit": "edited", "reject": "rejected"}[verdict],
        )

    async def expire_review(self, payload: dict[str, Any]) -> None:
        """后台任务：复核超时。老师一直没处理时按「打回」下发安全模板。"""
        if self.store is None:
            return
        task_id = str(payload.get("review_id") or "")
        task = await self.store.get_review_task(task_id)
        if task is None or not task.is_pending:
            return
        metrics.inc("reviews_timed_out_total")
        await self._finish_review(
            task,
            verdict="reject",
            content=None,
            reviewer_id=None,
            status="timeout",
        )

    async def _finish_review(
        self,
        task: ReviewTask,
        *,
        verdict: str,
        content: str | None,
        reviewer_id: str | None,
        status: str,
    ) -> dict[str, Any]:
        """复核的收尾：恢复图（或兜底）、落库、发事件、推 WS、清 checkpoint。"""
        assert self.store is not None
        payload = task.payload or {}
        final_text: str | None = None

        if self.qa is not None and self.qa.has_checkpoint(task.run_id):
            try:
                resumed = await self.qa.resume(
                    task.run_id, {"decision": verdict, "content": content}
                )
                final_text = resumed.get("final_text")
            except Exception:
                logger.exception("resume from checkpoint failed; fall back to payload")

        if final_text is None:
            # 进程重启 / 换实例：图状态没了，用落库草稿应用决策
            draft = str(payload.get("draft", ""))
            if verdict == "reject":
                final_text = content or REJECT_TEMPLATE
            else:
                final_text = content or draft

        ok = await self.store.decide_review_task(
            task.id,
            status=status,
            decision=verdict,
            final_content=final_text,
            decided_by=reviewer_id,
        )
        if not ok:
            raise ReviewAlreadyDecidedError(task.id)

        metrics.inc("reviews_decided_total", decision=verdict)
        cid = str(payload.get("correlation_id") or f"c-{uuid.uuid4().hex[:8]}")
        citations = payload.get("citations") or []

        await self._publish_and_collect(
            Event(
                type=EventType.REVIEW_DECIDED,
                source="reviewer" if reviewer_id else "workflow",
                learner_id=task.learner_id,
                data={
                    "review_id": task.id,
                    "decision": verdict,
                    "decided_by": reviewer_id,
                    "timed_out": status == "timeout",
                },
                correlation_id=cid,
            )
        )
        await self._publish_and_collect(
            Event(
                type=EventType.TEACHING_RESPONSE,
                source=self.tutor.name,
                learner_id=task.learner_id,
                data={
                    "knowledge_id": payload.get("knowledge_id", "general"),
                    "response": final_text,
                    "teaching_style": "socratic",
                    "reviewed": True,
                    "delivered_after_review": True,
                    "review_id": task.id,
                    "citations": citations,
                },
                correlation_id=cid,
            )
        )

        try:
            await self.store.append_conversation(
                task.learner_id, "tutor", final_text, cid
            )
        except Exception:
            logger.exception("persist reviewed answer failed")

        # 有在线连接就即时推送，不用等前端轮询
        with suppress(Exception):
            await manager.send(
                task.learner_id,
                {
                    "event_type": "review.decided",
                    "review_id": task.id,
                    "decision": verdict,
                    "timed_out": status == "timeout",
                    "response": final_text,
                    "citations": citations,
                },
            )

        # 复核结束，图状态没用了，顺手回收（memory checkpointer 长跑必涨内存）
        if self.qa is not None:
            with suppress(Exception):
                await self.qa.cleanup(task.run_id)

        return {
            "review_id": task.id,
            "status": status,
            "decision": verdict,
            "final_content": final_text,
        }

    def get_learner_progress(self,learner_id: str) -> dict[str,Any]:
        model = self.learner_models.get(learner_id)
        if model is None:
            return {"learner_id": learner_id,"status": "no_data"}
        return {
            "learner_id": learner_id,
            "progress":model.get_overall_progress(),
            "weak_points":[
                {"id":s.knowledge_id, "mastery": round(s.mastery,4)} for s in model.get_weak_points()
            ],
            "strong_points":[
                {"id":s.knowledge_id, "mastery": round(s.mastery,4)} for s in model.get_strong_points()
            ],
        }

