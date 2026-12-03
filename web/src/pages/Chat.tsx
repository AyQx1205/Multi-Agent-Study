import { useMutation, useQuery } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";

import { api } from "../api/endpoints";
import type { ApiEvent, Citation } from "../api/types";
import { useAuth } from "../auth/AuthProvider";
import { useRealtime } from "../realtime/socket";

interface Bubble {
  id: string;
  role: "student" | "tutor" | "system";
  text: string;
  citations?: Citation[];
  pendingReview?: boolean;
  reviewId?: string;
  timedOut?: boolean;
}

let seq = 0;
const nextId = () => `m${++seq}`;

function teachingFrom(events: ApiEvent[]): ApiEvent | undefined {
  return [...events].reverse().find((event) => event.type === "tutor.teaching_response");
}

export function ChatPage() {
  const { user } = useAuth();
  const learnerId = user?.id ?? "";
  const [knowledgeId, setKnowledgeId] = useState("general");
  const [input, setInput] = useState("");
  const [bubbles, setBubbles] = useState<Bubble[]>([]);
  const pollTimers = useRef<number[]>([]);

  const graph = useQuery({ queryKey: ["graph"], queryFn: api.graph, staleTime: 10 * 60_000 });
  const history = useQuery({
    queryKey: ["conversations", learnerId],
    queryFn: () => api.conversations(learnerId, 20),
    enabled: Boolean(learnerId),
  });

  useEffect(() => {
    if (!history.data) return;
    setBubbles(
      history.data.items.map((item) => ({
        id: nextId(),
        role: item.role === "student" ? "student" : "tutor",
        text: item.content,
      })),
    );
  }, [history.data]);

  useEffect(() => () => pollTimers.current.forEach((timer) => window.clearTimeout(timer)), []);

  const nodes = useMemo(() => graph.data?.nodes ?? [], [graph.data]);

  function replacePending(reviewId: string, text: string, citations?: Citation[], timedOut = false) {
    setBubbles((previous) =>
      previous.map((bubble) =>
        bubble.reviewId === reviewId
          ? { ...bubble, pendingReview: false, text, citations, timedOut }
          : bubble,
      ),
    );
  }

  // 老师处理完会推 review.decided（或 teaching_response.delivered_after_review）
  useRealtime(
    (event: ApiEvent) => {
      const delivered =
        event.type === "review.decided" ||
        (event.type === "tutor.teaching_response" && event.data.delivered_after_review);
      if (!delivered) return;
      const reviewId = String(event.data.review_id ?? "");
      const text = String(event.data.response ?? "");
      if (reviewId && text) {
        replacePending(reviewId, text, (event.data.citations as Citation[]) ?? []);
      }
    },
    [learnerId],
  );

  const ask = useMutation({
    mutationFn: async (text: string) => api.ask(knowledgeId, text),
    onSuccess: (data) => {
      const events = (data.events ?? []) as ApiEvent[];
      const teaching = teachingFrom(events);
      if (!teaching) {
        setBubbles((previous) => [
          ...previous,
          { id: nextId(), role: "system", text: "老师暂时没有回复，请稍后再试。" },
        ]);
        return;
      }
      if (teaching.data.pending_review) {
        const reviewId = String(teaching.data.review_id ?? "");
        setBubbles((previous) => [
          ...previous,
          {
            id: nextId(),
            role: "tutor",
            text: "老师正在确认这个回答…",
            pendingReview: true,
            reviewId,
          },
        ]);
        startPolling(reviewId);
        return;
      }
      setBubbles((previous) => [
        ...previous,
        {
          id: nextId(),
          role: "tutor",
          text: String(teaching.data.response ?? ""),
          citations: (teaching.data.citations as Citation[]) ?? [],
        },
      ]);
    },
    onError: (error) => {
      setBubbles((previous) => [
        ...previous,
        { id: nextId(), role: "system", text: `发送失败：${(error as Error).message}` },
      ]);
    },
  });

  /** WS 不可用时的兜底：15 秒一轮，最多 60 秒。 */
  function startPolling(reviewId: string) {
    [15_000, 30_000, 45_000, 60_000].forEach((delay) => {
      const timer = window.setTimeout(async () => {
        try {
          const data = await api.events(learnerId, 30);
          const delivered = data.events
            .filter(
              (event) =>
                event.type === "tutor.teaching_response" &&
                event.data.delivered_after_review &&
                String(event.data.review_id ?? "") === reviewId,
            )
            .pop();
          if (delivered) {
            replacePending(
              reviewId,
              String(delivered.data.response ?? ""),
              (delivered.data.citations as Citation[]) ?? [],
            );
          }
        } catch {
          /* 轮询失败静默重试下一轮 */
        }
      }, delay);
      pollTimers.current.push(timer);
    });
  }

  function send() {
    const text = input.trim();
    if (!text || ask.isPending) return;
    setBubbles((previous) => [...previous, { id: nextId(), role: "student", text }]);
    setInput("");
    ask.mutate(text);
  }

  return (
    <div className="space-y-4">
      <div className="card">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h2 className="text-base font-semibold">向老师提问</h2>
          <label className="flex items-center gap-2 text-xs text-slate-500">
            知识点
            <select
              className="input !w-auto !py-1"
              value={knowledgeId}
              onChange={(event) => setKnowledgeId(event.target.value)}
            >
              <option value="general">随便聊聊</option>
              {nodes.map((node) => (
                <option key={node.id} value={node.id}>
                  {node.name}
                </option>
              ))}
            </select>
          </label>
        </div>
        <p className="mt-2 text-xs text-slate-500">
          回答会先过一遍护栏：疑似直接给答案或多问的，会转给老师确认后再发给你。
        </p>
      </div>

      <div className="space-y-3">
        {bubbles.map((bubble) => (
          <div
            key={bubble.id}
            className={`flex ${bubble.role === "student" ? "justify-end" : "justify-start"}`}
          >
            <div
              className={`max-w-[80%] rounded-2xl px-4 py-2.5 text-sm ${
                bubble.role === "student"
                  ? "bg-indigo-600 text-white"
                  : bubble.role === "system"
                    ? "bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-100"
                    : "bg-white text-slate-800 shadow-sm dark:bg-slate-800 dark:text-slate-100"
              }`}
            >
              {bubble.pendingReview && (
                <p className="mb-1 text-xs text-slate-500 dark:text-slate-400">
                  等待老师确认…
                </p>
              )}
              <p className="whitespace-pre-wrap">{bubble.text}</p>
              {bubble.citations && bubble.citations.length > 0 && (
                <details className="mt-2 text-xs text-slate-500 dark:text-slate-400">
                  <summary className="cursor-pointer">参考资料（{bubble.citations.length}）</summary>
                  <ul className="mt-1 space-y-1">
                    {bubble.citations.map((citation, index) => (
                      <li key={`${bubble.id}-c${index}`}>
                        [{index + 1}] {citation.title ?? citation.knowledge_id} ·{" "}
                        {citation.text ?? ""}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </div>
          </div>
        ))}
      </div>

      <div className="card">
        <div className="flex gap-2">
          <input
            className="input"
            placeholder="说说你卡在哪一步…"
            value={input}
            onChange={(event) => setInput(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") send();
            }}
          />
          <button className="btn-primary shrink-0" onClick={send} disabled={ask.isPending}>
            {ask.isPending ? "思考中…" : "发送"}
          </button>
        </div>
      </div>
    </div>
  );
}