import { useMutation, useQuery } from "@tanstack/react-query";
import { useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";

import { newIdempotencyKey } from "../api/client";
import { api } from "../api/endpoints";
import type { ApiEvent, SubmitResponse } from "../api/types";

interface Hint {
  level: string;
  text: string;
}

function extractHints(events: ApiEvent[]): Hint[] {
  return events
    .filter((event) => event.type === "hint.hint_response")
    .map((event) => ({
      level: String(event.data.level ?? ""),
      text: String(event.data.hint ?? event.data.text ?? event.data.response ?? ""),
    }))
    .filter((hint) => hint.text.length > 0);
}

export function QuizPage() {
  const { questionId = "" } = useParams();
  const [answer, setAnswer] = useState("");
  const [result, setResult] = useState<SubmitResponse | null>(null);
  const [hints, setHints] = useState<Hint[]>([]);
  const startedAt = useRef(Date.now());
  // 幂等键按「题目 + 这一份答案」复用：网络重试不会重复计分，改答案则换新键
  const keyRef = useRef<{ answer: string; key: string; questionId: string }>({
    answer: "",
    key: newIdempotencyKey(),
    questionId,
  });

  const question = useQuery({
    queryKey: ["question", questionId],
    queryFn: () => api.question(questionId),
    enabled: Boolean(questionId),
  });

  const submit = useMutation({
    mutationFn: async () => {
      if (keyRef.current.answer !== answer || keyRef.current.questionId !== questionId) {
        keyRef.current = { answer, key: newIdempotencyKey(), questionId };
      }
      return api.submit(
        {
          question_id: questionId,
          answer: answer.trim(),
          time_spent_seconds: Math.round((Date.now() - startedAt.current) / 1000),
        },
        keyRef.current.key,
      );
    },
    onSuccess: (data) => {
      setResult(data);
      setHints((previous) => {
        const merged = [...previous, ...extractHints(data.events)];
        // 同一级别的提示只保留最新一条
        const byLevel = new Map<string, Hint>();
        merged.forEach((hint) => byLevel.set(hint.level || String(byLevel.size), hint));
        return [...byLevel.values()];
      });
    },
  });

  const options = useMemo(() => question.data?.options ?? [], [question.data]);

  if (question.isLoading) {
    return <div className="card text-sm text-slate-500">加载题目…</div>;
  }
  if (question.isError || !question.data) {
    return (
      <div className="card space-y-2">
        <p className="text-sm text-red-600">题目加载失败。</p>
        <Link className="btn-ghost" to="/practice">
          返回题目列表
        </Link>
      </div>
    );
  }

  const questionData = question.data;
  const answered = result !== null;

  return (
    <div className="space-y-4">
      <div className="card">
        <div className="flex items-center justify-between text-xs text-slate-500">
          <span>
            {questionData.knowledge_id} · 难度 {questionData.difficulty}
          </span>
          <span>{questionData.type === "choice" ? "选择题" : "填空题"}</span>
        </div>
        <p className="mt-3 text-lg leading-relaxed">{questionData.stem}</p>

        {questionData.type === "choice" && options.length > 0 ? (
          <div className="mt-4 grid gap-2">
            {options.map((option, index) => (
              <button
                key={option}
                type="button"
                disabled={answered}
                onClick={() => setAnswer(option)}
                className={`rounded-xl border px-4 py-2 text-left text-sm transition ${
                  answer === option
                    ? "border-indigo-500 bg-indigo-50 dark:bg-indigo-950"
                    : "border-slate-300 hover:bg-slate-50 dark:border-slate-700 dark:hover:bg-slate-800"
                }`}
              >
                <span className="mr-2 text-slate-400">{String.fromCharCode(65 + index)}</span>
                {option}
              </button>
            ))}
          </div>
        ) : (
          <input
            className="input mt-4"
            placeholder="输入你的答案"
            value={answer}
            disabled={answered}
            onChange={(event) => setAnswer(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && answer.trim() && !answered) submit.mutate();
            }}
          />
        )}

        <div className="mt-4 flex items-center gap-3">
          <button
            className="btn-primary"
            disabled={!answer.trim() || answered || submit.isPending}
            onClick={() => submit.mutate()}
          >
            {submit.isPending ? "提交中…" : "提交答案"}
          </button>
          {answered && (
            <Link className="btn-ghost" to="/practice">
              换一题
            </Link>
          )}
          {submit.isError && (
            <span className="text-sm text-red-600">
              提交失败：{(submit.error as Error).message}
            </span>
          )}
        </div>
      </div>

      {result && (
        <div
          className={`card border-l-4 ${
            result.is_correct ? "border-l-emerald-500" : "border-l-amber-500"
          }`}
        >
          <p className="text-sm font-medium">
            {result.is_correct ? "答对了" : "还不对"}
            {result.replayed && <span className="ml-2 text-xs text-slate-500">（重复提交，已去重）</span>}
          </p>

          {result.answer_revealed && result.correct_answer && (
            <div className="mt-3 rounded-xl bg-slate-100 p-3 text-sm dark:bg-slate-800">
              <p>
                正确答案：<b>{result.correct_answer}</b>
              </p>
              {result.explanation && <p className="mt-1 text-slate-600 dark:text-slate-300">{result.explanation}</p>}
            </div>
          )}
          {!result.answer_revealed && !result.is_correct && (
            <p className="mt-2 text-sm text-slate-500">
              再想想。答案会在你尝试后按规则揭示。
            </p>
          )}

          {hints.length > 0 && (
            <div className="mt-4 space-y-2">
              <p className="text-xs font-medium text-slate-500">提示</p>
              {hints.map((hint) => (
                <p
                  key={`${hint.level}-${hint.text}`}
                  className="rounded-lg bg-indigo-50 px-3 py-2 text-sm text-indigo-900 dark:bg-indigo-950 dark:text-indigo-100"
                >
                  {hint.text}
                </p>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}