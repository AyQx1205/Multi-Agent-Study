from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from app.agents.base import BaseAgent
from app.core.cache import BoundedCache
from app.core.events import Event, EventType
from app.core.timeutil import ensure_utc, parse_iso_utc, utcnow

logger = logging.getLogger(__name__)


class LearningState(str, Enum):
    FOCUSED = "focused"
    STRUGGLING = "struggling"
    FRUSTRATED = "frustrated"
    BORED = "bored"
    FATIGUED = "fatigued"
    IDLE = "idle"


class LearnerEngagement:
    """单个学习者的行为特征窗口。"""

    def __init__(self, learner_id: str, clock: Callable[[], datetime] | None = None) -> None:
        self.learner_id = learner_id
        self._clock = clock or utcnow
        self.state = LearningState.FOCUSED
        self.recent_results: list[bool] = []
        self.recent_response_times: list[float] = []
        self.session_start = ensure_utc(self._clock()) or utcnow()
        self.last_activity = ensure_utc(self._clock()) or utcnow()
        self.consecutive_errors = 0
        self.consecutive_correct = 0
        self.total_interactions = 0
        self.encouragement_count = 0

    @property
    def session_duration_minutes(self) -> float:
        now = ensure_utc(self._clock()) or utcnow()
        start = ensure_utc(self.session_start) or now
        return (now - start).total_seconds() / 60

    @property
    def idle_seconds(self) -> float:
        now = ensure_utc(self._clock()) or utcnow()
        last = ensure_utc(self.last_activity) or now
        return (now - last).total_seconds()

    @property
    def recent_accuracy(self) -> float:
        window = self.recent_results[-10:]
        return sum(window) / len(window) if window else 0.5

    @property
    def avg_response_time(self) -> float:
        window = self.recent_response_times[-10:]
        return sum(window) / len(window) if window else 0.0

    def start_new_session(self, now: datetime | None = None) -> None:
        """开一段新会话：重置会话计时和会话内统计。

        `session_start` 如果只在对象创建时设置一次，进程跑满 45 分钟后，
        该学生**下一题**就会被判成「疲劳」——这是错误的。
        """
        self.session_start = ensure_utc(now) or utcnow()
        self.recent_results.clear()
        self.recent_response_times.clear()
        self.consecutive_errors = 0
        self.consecutive_correct = 0
        self.encouragement_count = 0

    # ── 可序列化状态：随提交事务落库，重启后恢复 ──
    def to_payload(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "recent_results": list(self.recent_results[-20:]),
            "recent_response_times": list(self.recent_response_times[-20:]),
            "session_start": self.session_start.isoformat(),
            "last_activity": self.last_activity.isoformat(),
            "consecutive_errors": self.consecutive_errors,
            "consecutive_correct": self.consecutive_correct,
            "total_interactions": self.total_interactions,
            "encouragement_count": self.encouragement_count,
        }

    def from_payload(self, payload: dict[str, Any]) -> None:
        if not payload:
            return
        try:
            self.state = LearningState(payload.get("state", LearningState.FOCUSED.value))
        except ValueError:
            self.state = LearningState.FOCUSED
        self.recent_results = [bool(x) for x in (payload.get("recent_results") or [])][-20:]
        self.recent_response_times = [
            float(x) for x in (payload.get("recent_response_times") or [])
        ][-20:]
        session_start = parse_iso_utc(payload.get("session_start"))
        if session_start is not None:
            self.session_start = session_start
        last_activity = parse_iso_utc(payload.get("last_activity"))
        if last_activity is not None:
            self.last_activity = last_activity
        self.consecutive_errors = int(payload.get("consecutive_errors", 0))
        self.consecutive_correct = int(payload.get("consecutive_correct", 0))
        self.total_interactions = int(payload.get("total_interactions", 0))
        self.encouragement_count = int(payload.get("encouragement_count", 0))


class EngagementAgent(BaseAgent):
    def __init__(
        self,
        *args: Any,
        clock: Callable[[], datetime] | None = None,
        session_gap_seconds: int = 1800,
        cache_size: int = 5000,
        **kwargs: Any,
    ) -> None:
        self._clock = clock or utcnow
        self._session_gap_seconds = max(60, session_gap_seconds)
        self._engagements: dict[str, LearnerEngagement] = BoundedCache(
            cache_size, name="engagement"
        )
        super().__init__(*args, **kwargs)

    @property
    def subscribed_events(self) -> list[EventType]:
        return [
            EventType.STUDENT_SUBMISSION,
            EventType.ASSESSMENT_COMPLETE,
            EventType.STUDENT_MESSAGE,
        ]

    async def handle_event(self, event: Event) -> None:
        if event.type is EventType.STUDENT_SUBMISSION:
            await self._track_submission(event)
        elif event.type is EventType.ASSESSMENT_COMPLETE:
            await self._analyze(event)
        elif event.type is EventType.STUDENT_MESSAGE:
            self._get(event.learner_id).last_activity = ensure_utc(self._clock()) or utcnow()

    def _get(self, learner_id: str) -> LearnerEngagement:
        if learner_id not in self._engagements:
            self._engagements[learner_id] = LearnerEngagement(learner_id, self._clock)
        return self._engagements[learner_id]

    async def _track_submission(self, event: Event) -> None:
        eng = self._get(event.learner_id)
        is_correct = bool(event.data.get("is_correct", False))
        time_spent = float(event.data.get("time_spent_seconds", 0) or 0)

        now = ensure_utc(self._clock()) or utcnow()
        last = ensure_utc(eng.last_activity)
        if last is not None and (now - last) > timedelta(
            seconds=self._session_gap_seconds
        ):
            # 间隔够久，视为新一次学习会话，不要把上次的时长算进来。
            eng.start_new_session(now)
        eng.last_activity = now
        eng.total_interactions += 1
        eng.recent_results.append(is_correct)
        if time_spent > 0:
            eng.recent_response_times.append(time_spent)

        if is_correct:
            eng.consecutive_correct += 1
            eng.consecutive_errors = 0
        else:
            eng.consecutive_errors += 1
            eng.consecutive_correct = 0

        eng.recent_results = eng.recent_results[-20:]
        eng.recent_response_times = eng.recent_response_times[-20:]

    def export_state(self, learner_id: str) -> dict[str, Any]:
        eng = self._engagements.get(learner_id)
        return eng.to_payload() if eng is not None else {}

    def import_state(self, learner_id: str, payload: dict[str, Any]) -> None:
        if not payload:
            return
        self._get(learner_id).from_payload(payload)

    async def start_idle_watcher(self, interval: float = 30.0) -> None:
        """后台定时器：解决「IDLE 只在答题时才判定」的死代码问题。"""
        while True:
            await asyncio.sleep(interval)
            try:
                await self.check_idle()
            except Exception:
                logger.exception("[Engagement] idle watcher tick failed")

    async def check_idle(self, idle_threshold_seconds: float = 300) -> None:
        for eng in list(self._engagements.values()):
            if eng.idle_seconds > idle_threshold_seconds and eng.state is not LearningState.IDLE:
                eng.state = LearningState.IDLE
                logger.info("[Engagement] %s -> idle", eng.learner_id)
                await self.emit(
                    EventType.ENCOURAGEMENT,
                    eng.learner_id,
                    {
                        "message": "还在吗？需要帮忙随时说。",
                        "type": "idle_check",
                        "idle_seconds": round(eng.idle_seconds, 1),
                    },
                )

    async def _analyze(self, event: Event) -> None:
        # 提问也会触发 complete，但不是答题，跳过状态判定
        if event.data.get("context") == "student_question":
            self._get(event.learner_id).last_activity = ensure_utc(self._clock()) or utcnow()
            return

        eng = self._get(event.learner_id)
        previous = eng.state
        state = self._detect_state(eng)
        eng.state = state
        if state is not previous:
            logger.info("[Engagement] %s: %s -> %s", event.learner_id, previous.value, state.value)
            if state is LearningState.FRUSTRATED:
                await self._intervene_frustration(event.learner_id, eng, event.correlation_id)
            elif state is LearningState.BORED:
                await self._intervene_boredom(event.learner_id, eng, event.correlation_id)
            elif state is LearningState.FATIGUED:
                await self._intervene_fatigue(event.learner_id, eng, event.correlation_id)

        if state is LearningState.FOCUSED and eng.consecutive_correct >= 3:
            await self._encourage(event.learner_id, eng, event.correlation_id)

    def _detect_state(self, eng: LearnerEngagement) -> LearningState:
        """判定顺序 = 优先级，先判更紧急的。"""
        if eng.idle_seconds > 300:
            return LearningState.IDLE
        if eng.consecutive_errors >= 3:
            return LearningState.FRUSTRATED
        if eng.session_duration_minutes > 45 and eng.recent_accuracy < 0.5:
            return LearningState.FATIGUED
        if eng.recent_accuracy > 0.9 and eng.consecutive_correct >= 5:
            return LearningState.BORED
        if eng.consecutive_errors >= 1:
            return LearningState.STRUGGLING
        return LearningState.FOCUSED

    async def _intervene_frustration(
        self, learner_id: str, eng: LearnerEngagement, correlation_id: str | None
    ) -> None:
        await self.emit(
            EventType.ENGAGEMENT_ALERT,
            learner_id,
            {
                "alert_type": "frustration",
                "consecutive_errors": eng.consecutive_errors,
                "recent_accuracy": round(eng.recent_accuracy, 4),
                "message": "别灰心！犯错是学习的一部分，我们换一个方式来学习。",
            },
            correlation_id=correlation_id,
        )
        await self.emit(
            EventType.PACE_ADJUSTMENT,
            learner_id,
            {"action": "slow_down", "reason": "frustration_detected"},
            correlation_id=correlation_id,
        )

    async def _intervene_boredom(
        self, learner_id: str, eng: LearnerEngagement, correlation_id: str | None
    ) -> None:
        await self.emit(
            EventType.ENGAGEMENT_ALERT,
            learner_id,
            {
                "alert_type": "boredom",
                "consecutive_correct": eng.consecutive_correct,
                "recent_accuracy": round(eng.recent_accuracy, 4),
                "message": "你表现得非常棒！这些题目对你来说简单了，挑战更难的内容吧！",
            },
            correlation_id=correlation_id,
        )
        await self.emit(
            EventType.PACE_ADJUSTMENT,
            learner_id,
            {"action": "speed_up", "reason": "boredom_detected"},
            correlation_id=correlation_id,
        )

    async def _intervene_fatigue(
        self, learner_id: str, eng: LearnerEngagement, correlation_id: str | None
    ) -> None:
        await self.emit(
            EventType.ENCOURAGEMENT,
            learner_id,
            {
                "message": f"你已经学习了 {eng.session_duration_minutes:.0f} 分钟，建议休息 10 分钟再继续。",
                "type": "fatigue_break",
                "session_minutes": round(eng.session_duration_minutes, 1),
            },
            correlation_id=correlation_id,
        )

    async def _encourage(
        self, learner_id: str, eng: LearnerEngagement, correlation_id: str | None
    ) -> None:
        if eng.encouragement_count % 3 == 0:
            await self.emit(
                EventType.ENCOURAGEMENT,
                learner_id,
                {
                    "message": f"连续 {eng.consecutive_correct} 题全对！保持这个状态。",
                    "type": "positive_streak",
                    "streak": eng.consecutive_correct,
                },
                correlation_id=correlation_id,
            )
        eng.encouragement_count += 1
