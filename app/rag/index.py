"""RAG：题库/知识点的检索器。

选型说明：
- 这台机器装不了新依赖，所以不引入向量库，也不依赖 scikit-learn；
- 中文没有分词器时，**字符 bigram** 是效果/成本最平衡的切法（"绝对值" → 绝对/对值）；
- 打分用 BM25（信息检索的经典 baseline），实现 ~60 行、结果可解释；
- 将来要换稠密向量，只需实现同样的 `search()` 接口，调用方不用改。

**安全约束**：语料只允许包含题干、知识点名、标签。答案与解析绝不入库——
RAG 最常见的翻车就是把标准答案检索出来喂给模型，再被模型原样吐给学生。
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from app.core.content import Question
from app.core.knowledge_graph import KnowledgeGraph

logger = logging.getLogger(__name__)

# 只保留中英文数字，其余（标点、空格、符号）全部当作分隔符
_TOKEN_RE = re.compile(r"[\u4e00-\u9fffa-zA-Z0-9]+")


def tokenize(text: str) -> list[str]:
    """字符 bigram 切分：适合中文，且不需要分词器。"""
    tokens: list[str] = []
    for chunk in _TOKEN_RE.findall((text or "").lower()):
        if len(chunk) == 1:
            tokens.append(chunk)
            continue
        for index in range(len(chunk) - 1):
            tokens.append(chunk[index : index + 2])
    return tokens


@dataclass
class Doc:
    id: str
    kind: str  # question | knowledge
    knowledge_id: str
    title: str
    text: str
    tokens: list[str] = field(default_factory=list)


@dataclass
class Hit:
    id: str
    kind: str
    knowledge_id: str
    title: str
    text: str
    score: float

    def as_citation(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "knowledge_id": self.knowledge_id,
            "title": self.title,
            "text": self.text,
            "score": round(self.score, 4),
        }


class Bm25Index:
    """Okapi BM25，支持增量添加后一次性 fit。"""

    def __init__(self, *, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self._docs: list[Doc] = []
        self._df: Counter[str] = Counter()
        self._avg_len: float = 0.0
        self._fitted = False

    def __len__(self) -> int:
        return len(self._docs)

    def add(self, docs: list[Doc]) -> None:
        for doc in docs:
            doc.tokens = tokenize(f"{doc.title} {doc.text}")
            self._docs.append(doc)
        self._fitted = False

    def fit(self) -> None:
        self._df = Counter()
        for doc in self._docs:
            self._df.update(set(doc.tokens))
        total = sum(len(doc.tokens) for doc in self._docs)
        self._avg_len = (total / len(self._docs)) if self._docs else 0.0
        self._fitted = True

    def _idf(self, token: str) -> float:
        n = len(self._docs)
        df = self._df.get(token, 0)
        # BM25+ 的平滑写法：保证 idf 非负，避免高频词把分数拉成负数
        return math.log(1 + (n - df + 0.5) / (df + 0.5))

    def search(self, query: str, k: int = 3, min_score: float = 0.0) -> list[Hit]:
        if not self._fitted:
            self.fit()
        if not self._docs or not (query or "").strip():
            return []

        query_tokens = tokenize(query)
        if not query_tokens:
            return []

        hits: list[Hit] = []
        for doc in self._docs:
            counts = Counter(doc.tokens)
            length = len(doc.tokens)
            score = 0.0
            for token in query_tokens:
                tf = counts.get(token, 0)
                if not tf:
                    continue
                denominator = tf + self.k1 * (
                    1 - self.b + self.b * (length / self._avg_len if self._avg_len else 0)
                )
                score += self._idf(token) * (tf * (self.k1 + 1)) / denominator
            if score > min_score:
                hits.append(
                    Hit(
                        id=doc.id,
                        kind=doc.kind,
                        knowledge_id=doc.knowledge_id,
                        title=doc.title,
                        text=doc.text,
                        score=score,
                    )
                )

        hits.sort(key=lambda hit: hit.score, reverse=True)
        return hits[: max(1, k)]


def build_corpus(questions: list[Question], graph: KnowledgeGraph | None = None) -> list[Doc]:
    """从题库 + 知识点构图谱语料。

    只取 `stem` / 知识点名 / 标签；**不取 answer、accepted、explanation**。
    """
    docs: list[Doc] = []
    for question in questions:
        docs.append(
            Doc(
                id=question.id,
                kind="question",
                knowledge_id=question.knowledge_id,
                title=f"题目（{question.knowledge_id}）",
                text=question.stem,
            )
        )
    if graph is not None:
        for node in graph.nodes.values():
            parts = [node.name, *node.tags]
            docs.append(
                Doc(
                    id=f"kp-{node.id}",
                    kind="knowledge",
                    knowledge_id=node.id,
                    title=node.name,
                    text=" ".join(part for part in parts if part),
                )
            )
    return docs


def build_index(
    questions: list[Question], graph: KnowledgeGraph | None = None
) -> Bm25Index:
    index = Bm25Index()
    index.add(build_corpus(questions, graph))
    index.fit()
    logger.info("rag index ready (%d documents)", len(index))
    return index
