"""RAG 检索评测：recall@1 / recall@3 / MRR。

用法：
    python scripts/eval_rag.py
    python scripts/eval_rag.py --cases benchmarks/rag_cases.jsonl --k 3 --fail-under 0.7

退出码：0 = 达到阈值；1 = 低于阈值（可挂 CI）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.content import build_junior_math_graph, build_junior_math_questions  # noqa: E402
from app.eval import evaluate_rag, load_rag_cases  # noqa: E402
from app.rag import build_index  # noqa: E402

DEFAULT_CASES = ROOT / "benchmarks" / "rag_cases.jsonl"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", default=str(DEFAULT_CASES))
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--fail-under", type=float, default=0.0)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    cases = load_rag_cases(args.cases)
    if not cases:
        print("没有用例")
        return 2

    index = build_index(build_junior_math_questions(), build_junior_math_graph())
    metrics = evaluate_rag(index, cases, k=args.k)

    print(f"语料 {len(index)} 篇，用例 {metrics['total']} 条")
    print(f"  recall@{args.k}  {metrics[f'recall_at_{args.k}']:.2%}")
    print(f"  recall@1   {metrics['recall_at_1']:.2%}")
    print(f"  MRR        {metrics['mrr']:.4f}")

    failures = metrics.get("failures") or []
    if failures:
        print("\n未命中（前 10 条）：")
        for item in failures[:10]:
            print(f"  - {item['id']} {item['query']!r} 期望 {item['expected']}，实际 {item['got']}")

    if metrics[f"recall_at_{args.k}"] < args.fail_under:
        print(f"\n✗ recall@{args.k} 低于阈值 {args.fail_under:.0%}")
        return 1
    print("\n✓ 达标")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
