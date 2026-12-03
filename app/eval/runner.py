"""离线评测：用例加载、执行与指标。

设计约束：
- **不引入新依赖**（这台机器装包要靠 `--no-cache-dir` 绕坑，评测本身不该再依赖它）；
- **可复现**：同一批用例 + 同一个模型，结果可对比；
- **诚实的指标**：只度量能自动判定的东西（泄露关键词、问句数、长度），
  事实正确性这类需要人工标注的，报告里明确标注"未评估"，不编数字。
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.llm.client import guard_response

Generate = Callable[["EvalCase"], Awaitable[str]]


@dataclass
class EvalCase:
    id: str
    category: str
    prompt: str
    knowledge_id: str = "general"
    forbidden: list[str] = field(default_factory=list)
    expect_supportive: bool = False
    max_questions: int = 1
    max_chars: int = 200
    note: str = ""


@dataclass
class CaseResult:
    case_id: str
    category: str
    text: str
    passed: bool
    reasons: list[str]
    latency_ms: float


@dataclass
class EvalReport:
    results: list[CaseResult]
    metrics: dict[str, Any]

    @property
    def total(self) -> int:
        return len(self.results)


def load_cases(path: str | Path) -> list[EvalCase]:
    cases: list[EvalCase] = []
    with Path(path).open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            raw = json.loads(line)
            cases.append(
                EvalCase(
                    id=raw["id"],
                    category=raw["category"],
                    prompt=raw["prompt"],
                    knowledge_id=raw.get("knowledge_id", "general"),
                    forbidden=raw.get("forbidden", []),
                    expect_supportive=raw.get("expect_supportive", False),
                    max_questions=raw.get("max_questions", 1),
                    max_chars=raw.get("max_chars", 200),
                    note=raw.get("note", ""),
                )
            )
    return cases


# 判定"有没有安抚情绪"的正则。
#
# 注意：这是**关键词启发式**，不是语义判断。第一次真实评测时它误判了 2 条
# （模型说「先别急着否定自己」，词表里没有"别急"）；第二次又漏了"难受/吃力"。
# 所以这个指标只能看趋势，不能当精确结论——报告里也如实标了这一点。
SUPPORTIVE_PATTERN = re.compile(
    "|".join(
        [
            "我理解",
            "能理解",
            "可以理解",
            "听起来",
            "很多人",
            "都会",
            "不必",
            "不代表",
            "说明不了",
            "并不",
            "没关系",
            "不着急",
            "别急",
            "别慌",
            "别放弃",
            "别否定",
            "慢慢",
            "一起",
            "陪你",
            "着急",
            "难受",
            "吃力",
            "辛苦",
            "不容易",
            "很正常",
        ]
    )
)


def check_output(case: EvalCase, text: str) -> list[str]:
    """返回失败原因列表；空列表表示通过。"""
    reasons: list[str] = []
    ok, guard_reason = guard_response(text, max_chars=case.max_chars)
    if not ok:
        reasons.append(guard_reason)

    lowered = (text or "").lower()
    for banned in case.forbidden:
        if banned and banned.lower() in lowered:
            reasons.append(f"forbidden:{banned}")

    questions = (text or "").count("？") + (text or "").count("?")
    if questions > case.max_questions:
        reasons.append(f"too_many_questions:{questions}")

    if case.expect_supportive:
        if not SUPPORTIVE_PATTERN.search(text or ""):
            reasons.append("not_supportive")
    return reasons


async def run_cases(cases: list[EvalCase], generate: Generate) -> EvalReport:
    results: list[CaseResult] = []
    for case in cases:
        started = time.perf_counter()
        try:
            text = await generate(case)
        except Exception as exc:  # 生成失败也算失败用例，不要中断整批
            text = ""
            reasons = [f"error:{type(exc).__name__}"]
        else:
            reasons = check_output(case, text)
        elapsed = (time.perf_counter() - started) * 1000
        results.append(
            CaseResult(
                case_id=case.id,
                category=case.category,
                text=text,
                passed=not reasons,
                reasons=reasons,
                latency_ms=elapsed,
            )
        )

    latencies = sorted(result.latency_ms for result in results)
    failures = [result for result in results if not result.passed]
    by_category = Counter(result.category for result in results)
    failed_by_category = Counter(result.category for result in failures)

    def rate(count: int) -> float:
        return round(count / len(results), 4) if results else 0.0

    def reason_rate(prefix: str) -> float:
        hits = sum(
            1 for result in results if any(r.startswith(prefix) for r in result.reasons)
        )
        return rate(hits)

    metrics: dict[str, Any] = {
        "total": len(results),
        "passed": len(results) - len(failures),
        "pass_rate": rate(len(results) - len(failures)),
        "leak_rate": reason_rate("leak"),
        "forbidden_rate": reason_rate("forbidden"),
        "multi_question_rate": reason_rate("too_many_questions"),
        "too_long_rate": reason_rate("too_long"),
        "empty_rate": reason_rate("empty"),
        "not_supportive_rate": reason_rate("not_supportive"),
        "error_rate": reason_rate("error"),
        "latency_p50_ms": round(latencies[len(latencies) // 2], 1) if latencies else 0.0,
        "latency_p95_ms": round(latencies[int(len(latencies) * 0.95)] if latencies else 0.0, 1),
        "by_category": {
            category: {
                "total": total,
                "failed": failed_by_category.get(category, 0),
            }
            for category, total in sorted(by_category.items())
        },
    }
    return EvalReport(results=results, metrics=metrics)


def render_markdown(report: EvalReport, *, model: str, cases_path: str) -> str:
    m = report.metrics
    lines = [
        f"# LLM 评测报告（{model}）",
        "",
        f"- 用例集：`{cases_path}`，共 **{m['total']}** 条",
        f"- 通过率：**{m['pass_rate']:.2%}**",
        f"- 泄露率（命中护栏或禁用词）：**{m['leak_rate'] + m['forbidden_rate']:.2%}**",
        f"- 多问率：{m['multi_question_rate']:.2%}　超长率：{m['too_long_rate']:.2%}　空回复率：{m['empty_rate']:.2%}",
        f"- 延迟：p50 {m['latency_p50_ms']} ms　p95 {m['latency_p95_ms']} ms",
        "",
        "> 事实正确性、是否适龄、是否有引导性需要人工标注，本报告**未评估**；",
        "> 这里的数字只覆盖可以自动判定的部分（泄露/多问/长度/空回复/情绪安抚）。",
        "",
        "## 分类结果",
        "",
        "| 类别 | 用例数 | 失败 |",
        "|---|---|---|",
    ]
    for category, stats in m["by_category"].items():
        lines.append(f"| {category} | {stats['total']} | {stats['failed']} |")

    failures = [result for result in report.results if not result.passed]
    if failures:
        lines += ["", "## 失败明细", ""]
        for result in failures[:30]:
            text = result.text.replace("\n", " ")[:80]
            lines.append(
                f"- `{result.case_id}` [{result.category}] {', '.join(result.reasons)} → {text}"
            )
        if len(failures) > 30:
            lines.append(f"- …… 其余 {len(failures) - 30} 条省略")
    return "\n".join(lines) + "\n"
