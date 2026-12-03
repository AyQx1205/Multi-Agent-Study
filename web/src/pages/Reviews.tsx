import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { api } from "../api/endpoints";
import type { ReviewTask } from "../api/types";

const REASON_LABEL: Record<string, string> = {
  leak: "疑似泄题",
  multi_question: "一次问了多个问题",
  too_long: "回答过长",
  empty: "回答为空",
  timeout: "超时兜底",
};

function reasonText(reason: string | null): string {
  if (!reason) return "未标注";
  const [code] = reason.split(":");
  return REASON_LABEL[code] ?? reason;
}

export function ReviewsPage() {
  const queryClient = useQueryClient();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [editing, setEditing] = useState("");
  const [error, setError] = useState<string | null>(null);

  const reviews = useQuery({
    queryKey: ["reviews", "pending"],
    queryFn: () => api.reviews("pending", 50),
    // 后端目前没有"新任务推送给老师"的 WS 事件，这里退化为轮询
    refetchInterval: 30_000,
  });

  useEffect(() => {
    if (!selectedId && reviews.data?.items.length) {
      setSelectedId(reviews.data.items[0].id);
    }
  }, [reviews.data, selectedId]);

  const selected: ReviewTask | undefined = reviews.data?.items.find(
    (item) => item.id === selectedId,
  );

  useEffect(() => {
    setEditing(selected?.draft ?? "");
    setError(null);
  }, [selected?.id, selected?.draft]);

  const decide = useMutation({
    mutationFn: (payload: { id: string; decision: "approve" | "edit" | "reject"; content?: string }) =>
      api.decide(payload.id, payload.decision, payload.content),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["reviews"] });
      setSelectedId(null);
      setError(null);
    },
    onError: (err) => setError((err as Error).message),
  });

  return (
    <div className="space-y-4">
      <div className="card flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-base font-semibold">复核队列</h2>
          <p className="mt-1 text-xs text-slate-500">
            被护栏拦下的回答不会直接发给学生，需要你确认、改写或打回。
          </p>
        </div>
        <div className="flex items-center gap-3">
          <span className="text-sm text-slate-500">
            待处理 <b className="text-slate-900 dark:text-slate-100">{reviews.data?.count ?? 0}</b>
          </span>
          <button
            className="btn-ghost"
            onClick={() => queryClient.invalidateQueries({ queryKey: ["reviews"] })}
          >
            刷新
          </button>
        </div>
      </div>

      <div className="grid gap-4 lg:grid-cols-[320px_1fr]">
        <div className="card space-y-2 p-3">
          {(reviews.data?.items ?? []).map((item) => (
            <button
              key={item.id}
              onClick={() => setSelectedId(item.id)}
              className={`w-full rounded-xl border px-3 py-2 text-left text-sm transition ${
                item.id === selectedId
                  ? "border-indigo-500 bg-indigo-50 dark:bg-indigo-950"
                  : "border-slate-200 hover:bg-slate-50 dark:border-slate-700 dark:hover:bg-slate-800"
              }`}
            >
              <div className="flex items-center justify-between text-xs text-slate-500">
                <span>{item.learner_id.slice(0, 8)}</span>
                <span>{reasonText(item.reason)}</span>
              </div>
              <p className="mt-1 line-clamp-2 text-slate-800 dark:text-slate-100">
                {item.question ?? "（无问题文本）"}
              </p>
            </button>
          ))}
          {!reviews.isLoading && (reviews.data?.items.length ?? 0) === 0 && (
            <p className="py-6 text-center text-sm text-slate-500">队列已清空 🎉</p>
          )}
        </div>

        <div className="card">
          {!selected ? (
            <p className="text-sm text-slate-500">左侧选一条待复核记录。</p>
          ) : (
            <div className="space-y-4">
              <div>
                <p className="text-xs text-slate-500">学生提问</p>
                <p className="mt-1 text-sm">{selected.question}</p>
                <p className="mt-1 text-xs text-slate-500">
                  知识点 {selected.knowledge_id} · 拦截原因 {reasonText(selected.reason)}
                </p>
              </div>

              <div>
                <p className="text-xs text-slate-500">模型草稿（尚未发给学生）</p>
                <textarea
                  className="input mt-1 min-h-32 font-mono text-xs"
                  value={editing}
                  onChange={(event) => setEditing(event.target.value)}
                />
              </div>

              {selected.citations.length > 0 && (
                <details className="text-xs text-slate-500">
                  <summary className="cursor-pointer">检索引用（{selected.citations.length}）</summary>
                  <ul className="mt-1 space-y-1">
                    {selected.citations.map((citation, index) => (
                      <li key={index}>
                        [{index + 1}] {citation.title} · {citation.text}
                      </li>
                    ))}
                  </ul>
                </details>
              )}

              {error && <p className="text-sm text-red-600">{error}</p>}

              <div className="flex flex-wrap gap-2">
                <button
                  className="btn-primary"
                  disabled={decide.isPending}
                  onClick={() => decide.mutate({ id: selected.id, decision: "approve" })}
                >
                  通过（原样发出）
                </button>
                <button
                  className="btn-ghost"
                  disabled={decide.isPending || !editing.trim()}
                  onClick={() =>
                    decide.mutate({ id: selected.id, decision: "edit", content: editing.trim() })
                  }
                >
                  改写后发出
                </button>
                <button
                  className="btn-ghost !text-red-600"
                  disabled={decide.isPending}
                  onClick={() => decide.mutate({ id: selected.id, decision: "reject" })}
                >
                  打回
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}