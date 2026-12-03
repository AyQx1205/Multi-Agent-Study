"""RAG 检索评测：recall@k 与 MRR。

用例里的 query 是**自然语言问题**，刻意不直接包含知识点名，
否则语料里本来就有这个名字，recall 会虚高。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class RagCase:
    id: str
    query: str
    expected: str  # 期望命中的 knowledge_id


def load_rag_cases(path: str | Path) -> list[RagCase]:
    cases: list[RagCase] = []
    with Path(path).open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            raw = json.loads(line)
            cases.append(
                RagCase(id=raw["id"], query=raw["query"], expected=raw["expected"])
            )
    return cases


def evaluate_rag(index: Any, cases: list[RagCase], *, k: int = 3) -> dict[str, Any]:
    """返回 recall@1 / recall@k / MRR；index 只需提供 search(query, k, min_score)。"""
    if not cases:
        return {"total": 0, "recall_at_1": 0.0, f"recall_at_{k}": 0.0, "mrr": 0.0}

    hits_at_1 = 0
    hits_at_k = 0
    reciprocal_rank = 0.0
    failures: list[dict[str, str]] = []

    for case in cases:
        results = index.search(case.query, k=max(k, 5), min_score=0.0)
        knowledge_ids = [hit.knowledge_id for hit in results]
        if knowledge_ids and knowledge_ids[0] == case.expected:
            hits_at_1 += 1
        if case.expected in knowledge_ids[:k]:
            hits_at_k += 1
            rank = knowledge_ids.index(case.expected) + 1
            reciprocal_rank += 1.0 / rank
        else:
            failures.append(
                {
                    "id": case.id,
                    "query": case.query,
                    "expected": case.expected,
                    "got": ",".join(knowledge_ids[:k]) or "-",
                }
            )

    total = len(cases)
    return {
        "total": total,
        "recall_at_1": round(hits_at_1 / total, 4),
        f"recall_at_{k}": round(hits_at_k / total, 4),
        "mrr": round(reciprocal_rank / total, 4),
        "failures": failures,
    }
