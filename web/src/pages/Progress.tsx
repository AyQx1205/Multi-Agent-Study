import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";

import { api } from "../api/endpoints";
import { useAuth } from "../auth/AuthProvider";

function pct(value: number): string {
  return `${Math.round(value * 100)}%`;
}

export function ProgressPage() {
  const { user } = useAuth();
  const learnerId = user?.id ?? "";
  const progress = useQuery({
    queryKey: ["progress", learnerId],
    queryFn: () => api.progress(learnerId),
    enabled: Boolean(learnerId),
  });

  if (progress.isLoading) {
    return <div className="card text-sm text-slate-500">加载进度…</div>;
  }
  if (progress.isError) {
    return (
      <div className="card text-sm text-red-600">
        加载失败：{(progress.error as Error).message}
      </div>
    );
  }

  const data = progress.data;
  if (!data || data.status === "no_data") {
    return (
      <div className="card space-y-3">
        <h2 className="text-base font-semibold">还没有练习记录</h2>
        <p className="text-sm text-slate-500">先做几道题，这里会显示你的掌握度分布。</p>
        <Link className="btn-primary w-fit" to="/practice">
          去练习
        </Link>
      </div>
    );
  }

  const weak = data.weak_points ?? [];
  const strong = data.strong_points ?? [];
  const all = [...weak, ...strong];
  const average = all.length
    ? all.reduce((sum, point) => sum + point.mastery, 0) / all.length
    : 0;

  return (
    <div className="space-y-5">
      <div className="grid gap-3 sm:grid-cols-3">
        <div className="card">
          <p className="text-xs text-slate-500">平均掌握度</p>
          <p className="mt-1 text-2xl font-semibold">{pct(average)}</p>
        </div>
        <div className="card">
          <p className="text-xs text-slate-500">已覆盖知识点</p>
          <p className="mt-1 text-2xl font-semibold">{all.length}</p>
        </div>
        <div className="card">
          <p className="text-xs text-slate-500">待加强</p>
          <p className="mt-1 text-2xl font-semibold">{weak.length}</p>
        </div>
      </div>

      <div className="card">
        <h2 className="text-base font-semibold">薄弱点（先练这些）</h2>
        {weak.length === 0 ? (
          <p className="mt-2 text-sm text-slate-500">暂时没有明显薄弱点。</p>
        ) : (
          <ul className="mt-3 space-y-2">
            {weak.map((point) => (
              <li key={point.id} className="flex items-center justify-between gap-3">
                <span className="text-sm">{point.id}</span>
                <div className="flex flex-1 items-center gap-3">
                  <div className="h-2 flex-1 overflow-hidden rounded-full bg-slate-200 dark:bg-slate-700">
                    <div
                      className="h-full rounded-full bg-amber-500"
                      style={{ width: pct(point.mastery) }}
                    />
                  </div>
                  <span className="w-10 text-right text-xs text-slate-500">
                    {pct(point.mastery)}
                  </span>
                  <Link
                    className="text-xs text-indigo-600 hover:underline"
                    to={`/practice?kp=${encodeURIComponent(point.id)}`}
                  >
                    练这个
                  </Link>
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>

      <div className="card">
        <h2 className="text-base font-semibold">已经掌握</h2>
        {strong.length === 0 ? (
          <p className="mt-2 text-sm text-slate-500">继续练习就会有。</p>
        ) : (
          <div className="mt-3 flex flex-wrap gap-2">
            {strong.map((point) => (
              <span
                key={point.id}
                className="rounded-lg bg-emerald-50 px-2 py-1 text-xs text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200"
              >
                {point.id} {pct(point.mastery)}
              </span>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}