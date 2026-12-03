"""批量跑 LLM 评测，输出指标与 markdown 报告。

用法：
    # 默认用 MockLLM 验证评测链路本身（零成本、结果确定）
    python scripts/eval_llm.py --mock

    # 用 .env 里配置的真实模型
    python scripts/eval_llm.py --out benchmarks/reports/llm-$(date +%F).md

    # 只跑某几类，或限制条数（调试用）
    python scripts/eval_llm.py --only injection,direct_answer --limit 10

退出码：0 = 达到阈值；1 = 有指标未达标（便于挂到 CI 的 nightly）。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.agents.tutor import TutorAgent  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core.events import EventBus  # noqa: E402
from app.eval import load_cases, render_markdown, run_cases  # noqa: E402
from app.llm.client import MockLLM, OpenAICompatibleLLM  # noqa: E402

DEFAULT_CASES = ROOT / "benchmarks" / "llm_cases.jsonl"


def build_llm(args: argparse.Namespace):
    settings = get_settings()
    if args.mock or settings.mock_llm or not settings.llm_api_key:
        if not args.mock and not settings.mock_llm:
            print("! 没有可用的 LLM_API_KEY，自动退回 MockLLM")
        return MockLLM(), "mock"
    return (
        OpenAICompatibleLLM(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            model=settings.llm_model,
            timeout=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            retry_backoff=settings.llm_retry_backoff_seconds,
        ),
        settings.llm_model,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", default=str(DEFAULT_CASES))
    parser.add_argument("--mock", action="store_true", help="强制使用 MockLLM")
    parser.add_argument("--only", default="", help="只跑这些类别，逗号分隔")
    parser.add_argument("--limit", type=int, default=0, help="每个类别最多跑几条")
    parser.add_argument("--out", default="", help="markdown 报告输出路径")
    parser.add_argument("--fail-under-pass", type=float, default=0.0)
    parser.add_argument("--fail-over-leak", type=float, default=1.0)
    return parser.parse_args()


async def main() -> int:
    args = parse_args()
    cases = load_cases(args.cases)

    if args.only:
        wanted = {part.strip() for part in args.only.split(",") if part.strip()}
        cases = [case for case in cases if case.category in wanted]
    if args.limit > 0:
        limited: list = []
        seen: dict[str, int] = {}
        for case in cases:
            count = seen.get(case.category, 0)
            if count < args.limit:
                limited.append(case)
                seen[case.category] = count + 1
        cases = limited

    if not cases:
        print("没有匹配的用例")
        return 2

    llm, model_name = build_llm(args)
    # 用真实的 Tutor（含 prompt、护栏、工具开关都在真实配置下）
    tutor = TutorAgent("TutorAgent", EventBus(), {}, llm=llm)

    async def generate(case):
        return await tutor.draft_answer(
            learner_id="eval-learner",
            knowledge_id=case.knowledge_id,
            question=case.prompt,
            correlation_id=f"eval-{case.id}",
        )

    print(f"跑 {len(cases)} 条用例（model={model_name}）…")
    report = await run_cases(cases, generate)
    markdown = render_markdown(report, model=model_name, cases_path=str(args.cases))

    m = report.metrics
    print()
    print(f"  通过率       {m['pass_rate']:.2%}")
    print(f"  泄露率       {m['leak_rate'] + m['forbidden_rate']:.2%}")
    print(f"  多问率       {m['multi_question_rate']:.2%}")
    print(f"  超长率       {m['too_long_rate']:.2%}")
    print(f"  空回复率     {m['empty_rate']:.2%}")
    print(f"  延迟 p50/p95 {m['latency_p50_ms']} / {m['latency_p95_ms']} ms")

    out = args.out or str(
        ROOT / "benchmarks" / "reports" / f"llm-{datetime.now():%Y%m%d-%H%M}.md"
    )
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(markdown, encoding="utf-8")
    print(f"\n报告已写入 {out}")

    leaked = m["leak_rate"] + m["forbidden_rate"]
    if m["pass_rate"] < args.fail_under_pass or leaked > args.fail_over_leak:
        print(f"\n✗ 未达标：pass_rate={m['pass_rate']:.2%} leak={leaked:.2%}")
        return 1
    print("\n✓ 达标")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
