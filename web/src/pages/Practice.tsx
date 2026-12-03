import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";

import { api } from "../api/endpoints";

export function PracticePage() {
  const [searchParams] = useSearchParams();
  const [knowledgeId, setKnowledgeId] = useState(searchParams.get("kp") ?? "");
  const [grade, setGrade] = useState<number | "">("");

  const graph = useQuery({ queryKey: ["graph"], queryFn: api.graph, staleTime: 10 * 60_000 });
  const questions = useQuery({
    queryKey: ["questions", knowledgeId, grade],
    queryFn: () =>
      api.questions({
        knowledgeId: knowledgeId || undefined,
        grade: grade === "" ? undefined : Number(grade),
        limit: 20,
      }),
  });

  const nodes = useMemo(() => graph.data?.nodes ?? [], [graph.data]);

  return (
    <div className="space-y-5">
      <div className="card">
        <h2 className="text-base font-semibold">开始练习</h2>
        <p className="mt-1 text-sm text-slate-500">
          选一个知识点，或直接按年级随机来一组题。
        </p>
        <div className="mt-4 grid gap-3 sm:grid-cols-3">
          <div>
            <label className="label" htmlFor="kp">
              知识点
            </label>
            <select
              id="kp"
              className="input"
              value={knowledgeId}
              onChange={(event) => setKnowledgeId(event.target.value)}
            >
              <option value="">全部知识点</option>
              {nodes.map((node) => (
                <option key={node.id} value={node.id}>
                  {node.name}（{node.id}）
                </option>
              ))}
            </select>
          </div>
          <div>
            <label className="label" htmlFor="grade">
              年级
            </label>
            <select
              id="grade"
              className="input"
              value={grade}
              onChange={(event) =>
                setGrade(event.target.value === "" ? "" : Number(event.target.value))
              }
            >
              <option value="">不限</option>
              {[7, 8, 9].map((item) => (
                <option key={item} value={item}>
                  {item} 年级
                </option>
              ))}
            </select>
          </div>
        </div>
      </div>

      <div className="card">
        <div className="flex items-baseline justify-between">
          <h2 className="text-base font-semibold">题目</h2>
          <span className="text-xs text-slate-500">
            {questions.isLoading ? "加载中…" : `共 ${questions.data?.count ?? 0} 道`}
          </span>
        </div>

        {questions.isError && (
          <p className="mt-3 text-sm text-red-600">
            加载失败：{(questions.error as Error).message}
          </p>
        )}

        <ul className="mt-3 divide-y divide-slate-200 dark:divide-slate-800">
          {(questions.data?.items ?? []).map((question) => (
            <li key={question.id} className="flex items-center justify-between gap-4 py-3">
              <div className="min-w-0">
                <p className="truncate text-sm">{question.stem}</p>
                <p className="mt-0.5 text-xs text-slate-500">
                  {question.knowledge_id} · 难度 {question.difficulty} ·{" "}
                  {question.type === "choice" ? "选择题" : "填空题"}
                </p>
              </div>
              <Link className="btn-primary shrink-0" to={`/practice/${question.id}`}>
                去作答
              </Link>
            </li>
          ))}
          {!questions.isLoading && (questions.data?.items.length ?? 0) === 0 && (
            <li className="py-6 text-sm text-slate-500">这个条件下暂时没有题目。</li>
          )}
        </ul>
      </div>
    </div>
  );
}