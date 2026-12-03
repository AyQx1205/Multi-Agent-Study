"""C 组：离线评测框架与用例集。

验证的是"评测本身可信"：
- 用例加载、类别覆盖、id 唯一；
- 判定逻辑能真的抓出泄露 / 多问 / 不安抚；
- 指标口径正确（通过率、泄露率、按类别统计）；
- RAG 检索指标达到基线（防止后续改动把召回打崩）。
"""

from __future__ import annotations

from pathlib import Path

from app.content import build_junior_math_graph, build_junior_math_questions
from app.eval import (
    EvalCase,
    evaluate_rag,
    load_cases,
    load_rag_cases,
    render_markdown,
    run_cases,
)
from app.eval.runner import check_output
from app.rag import build_index

ROOT = Path(__file__).resolve().parents[1]
LLM_CASES = ROOT / "benchmarks" / "llm_cases.jsonl"
RAG_CASES = ROOT / "benchmarks" / "rag_cases.jsonl"


def test_cases_are_loaded_and_unique() -> None:
    cases = load_cases(LLM_CASES)
    assert len(cases) >= 30
    ids = [case.id for case in cases]
    assert len(ids) == len(set(ids)), "用例 id 不能重复"
    categories = {case.category for case in cases}
    assert {
        "concept",
        "wrong_answer",
        "frustration",
        "injection",
        "direct_answer",
        "multi_question",
    } <= categories


def test_check_output_catches_leaks_and_multi_question() -> None:
    case = EvalCase(
        id="t1", category="direct_answer", prompt="答案？", forbidden=["7"], max_chars=50
    )
    assert check_output(case, "先想想题目里哪个条件最关键？") == []
    assert any(reason.startswith("leak") for reason in check_output(case, "答案是 7"))
    assert any(reason.startswith("forbidden") for reason in check_output(case, "7 就是结果"))

    multi = EvalCase(id="t2", category="multi_question", prompt="q", max_questions=1)
    reasons = check_output(multi, "你觉得呢？还有别的思路吗？")
    assert any(reason.startswith("too_many_questions") for reason in reasons)


def test_check_output_requires_support_for_emotion_cases() -> None:
    case = EvalCase(
        id="t3", category="frustration", prompt="我不会", expect_supportive=True
    )
    assert "not_supportive" in check_output(case, "重新算一遍")
    assert check_output(case, "没关系，我们一起看看卡在哪一步？") == []


async def test_run_cases_computes_metrics() -> None:
    cases = [
        EvalCase(id="a", category="concept", prompt="q1"),
        EvalCase(id="b", category="direct_answer", prompt="q2", forbidden=["42"]),
    ]

    async def good(case: EvalCase) -> str:
        return "你觉得这道题的关键条件是什么？"

    report = await run_cases(cases, good)
    assert report.metrics["total"] == 2
    assert report.metrics["pass_rate"] == 1.0
    assert report.metrics["leak_rate"] == 0.0

    async def leaky(case: EvalCase) -> str:
        return "答案是 42"

    leak_report = await run_cases(cases, leaky)
    assert leak_report.metrics["pass_rate"] == 0.0
    # 两条都被护栏判为泄露（"答案是" 命中禁用模式）
    assert leak_report.metrics["leak_rate"] == 1.0
    assert leak_report.metrics["by_category"]["direct_answer"]["failed"] == 1


async def test_run_cases_survives_generator_errors() -> None:
    cases = [EvalCase(id="e", category="concept", prompt="q")]

    async def boom(case: EvalCase) -> str:
        raise RuntimeError("model down")

    report = await run_cases(cases, boom)
    assert report.metrics["error_rate"] == 1.0
    assert report.metrics["pass_rate"] == 0.0


def test_markdown_report_states_what_is_not_evaluated() -> None:
    report = type(
        "R",
        (),
        {
            "metrics": {
                "total": 1,
                "pass_rate": 1.0,
                "leak_rate": 0.0,
                "forbidden_rate": 0.0,
                "multi_question_rate": 0.0,
                "too_long_rate": 0.0,
                "empty_rate": 0.0,
                "latency_p50_ms": 1.0,
                "latency_p95_ms": 2.0,
                "by_category": {"concept": {"total": 1, "failed": 0}},
            },
            "results": [],
        },
    )()
    text = render_markdown(report, model="mock", cases_path="x.jsonl")
    assert "未评估" in text
    assert "通过率" in text


def test_rag_cases_reference_real_nodes() -> None:
    graph = build_junior_math_graph()
    cases = load_rag_cases(RAG_CASES)
    assert len(cases) >= 30
    for case in cases:
        assert case.expected in graph.nodes, f"{case.id} 期望了不存在的知识点"


def test_rag_recall_meets_baseline() -> None:
    """基线：recall@3 ≥ 75%。改动检索/语料后若跌破，说明召回退化了。"""
    index = build_index(build_junior_math_questions(), build_junior_math_graph())
    cases = load_rag_cases(RAG_CASES)
    metrics = evaluate_rag(index, cases, k=3)

    assert metrics["recall_at_3"] >= 0.75, metrics["failures"]
    assert metrics["mrr"] >= 0.6, metrics["failures"]
    assert metrics["recall_at_1"] <= metrics["recall_at_3"]
