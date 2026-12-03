"""P4：RAG 检索（BM25 + 字符 bigram）。

重点验证三件事：
1. 语料里**没有答案/解析**（否则模型会把答案原样吐给学生）；
2. 检索真的能按语义找到相关知识点；
3. 检索结果进入 prompt 并以 citations 形式回给前端，且可关闭。
"""

from __future__ import annotations

from app.config import Settings
from app.content import build_junior_math_graph, build_junior_math_questions
from app.core.events import EventType
from app.llm.client import MockLLM
from app.orchestrator import AgentOrchestrator
from app.rag import Bm25Index, build_corpus, build_index, tokenize

QUESTIONS = build_junior_math_questions()
GRAPH = build_junior_math_graph()


def _index() -> Bm25Index:
    return build_index(QUESTIONS, GRAPH)


# ── 语料安全 ─────────────────────────────────────────────────────────────


def test_corpus_contains_only_stems_and_node_names() -> None:
    docs = build_corpus(QUESTIONS, GRAPH)
    question_docs = [d for d in docs if d.kind == "question"]
    assert len(question_docs) == len(QUESTIONS)

    by_id = {q.id: q for q in QUESTIONS}
    for doc in question_docs:
        question = by_id[doc.id]
        # 正文必须就是题干本身：不多带解析、也不带答案
        assert doc.text == question.stem
        if question.explanation:
            assert question.explanation not in doc.text
        assert "answer" not in doc.text.lower()


def test_answer_text_never_enters_corpus() -> None:
    """把「答案」当成查询词，不应该把带答案的文档检索出来。"""
    index = _index()
    hits = index.search("标准答案 解析", k=3)
    for hit in hits:
        # 命中的只能是题干/知识点，不能出现解析原文
        assert "答案是" not in hit.text
        assert "所以" not in hit.text[:2]


# ── 分词与打分 ───────────────────────────────────────────────────────────


def test_chinese_is_tokenized_as_char_bigrams() -> None:
    assert tokenize("绝对值") == ["绝对", "对值"]
    # 符号被当成分隔符：`x=4` 与 `x = 4` 切出来的 token 一致
    assert tokenize("x=4") == ["x", "4"]
    assert tokenize("x = 4") == ["x", "4"]


def test_search_returns_relevant_knowledge_point() -> None:
    index = _index()
    hits = index.search("绝对值是什么意思", k=3)
    assert hits
    assert any(hit.knowledge_id == "opposite_absolute" for hit in hits[:3])
    # 分数必须降序
    assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)


def test_search_respects_k_and_min_score() -> None:
    index = _index()
    assert len(index.search("方程", k=1)) <= 1
    assert index.search("方程", k=3, min_score=10_000) == []


def test_empty_query_and_empty_index() -> None:
    assert _index().search("", k=3) == []
    assert _index().search("   ", k=3) == []
    empty = Bm25Index()
    empty.fit()
    assert empty.search("绝对值", k=3) == []


def test_index_hit_exposes_citation_shape() -> None:
    hit = _index().search("勾股定理", k=1)[0]
    citation = hit.as_citation()
    assert set(citation) == {"id", "kind", "knowledge_id", "title", "text", "score"}
    assert citation["kind"] in {"question", "knowledge"}


# ── 与 Tutor 的集成 ──────────────────────────────────────────────────────


async def test_retrieved_context_reaches_prompt_and_response() -> None:
    llm = MockLLM(final_text="你先想想绝对值表示什么？")
    orch = AgentOrchestrator(
        llm=llm,
        rag_index=_index(),
        settings=Settings(rag_min_score=0.0),
    )
    events = await orch.ask_question("s1", "opposite_absolute", "绝对值到底是什么意思")

    prompt = llm.calls[-1][1]
    assert "<retrieved>" in prompt
    assert "</retrieved>" in prompt

    teaching = [e for e in events if e.type is EventType.TEACHING_RESPONSE]
    assert teaching
    citations = teaching[-1].data.get("citations")
    assert citations, "回答里应带上检索引用"
    assert citations[0]["knowledge_id"]
    assert len(citations[0]["text"]) <= 80


async def test_rag_can_be_disabled() -> None:
    llm = MockLLM(final_text="先说说你的思路？")
    orch = AgentOrchestrator(
        llm=llm,
        rag_index=_index(),
        settings=Settings(rag_enabled=False),
    )
    events = await orch.ask_question("s1", "opposite_absolute", "绝对值是什么意思")
    prompt = llm.calls[-1][1]
    assert "<retrieved>" not in prompt
    teaching = [e for e in events if e.type is EventType.TEACHING_RESPONSE]
    assert teaching[-1].data.get("citations") == []


async def test_retrieval_failure_does_not_break_chat() -> None:
    class BrokenIndex:
        def search(self, *_args, **_kwargs):
            raise RuntimeError("index exploded")

    llm = MockLLM(final_text="你先说说自己的理解？")
    orch = AgentOrchestrator(
        llm=llm, rag_index=BrokenIndex(), settings=Settings(rag_min_score=0.0)
    )
    events = await orch.ask_question("s1", "opposite_absolute", "绝对值")

    responses = [
        e.data.get("response")
        for e in events
        if e.type is EventType.TEACHING_RESPONSE
    ]
    assert "你先说说自己的理解？" in responses
