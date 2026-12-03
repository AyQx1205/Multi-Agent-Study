import { useQuery } from "@tanstack/react-query";

import { api } from "../api/endpoints";

function pct(value: number): string {
  return `${Math.round(value * 100)}%`;
}

function Bar({ label, value, tone }: { label: string; value: number; tone: string }) {
  return (
    <div>
      <div className="flex justify-between text-xs text-slate-500">
        <span>{label}</span>
        <span>{pct(value)}</span>
      </div>
      <div className="mt-1 h-2 overflow-hidden rounded-full bg-slate-200 dark:bg-slate-700">
        <div className={`h-full rounded-full ${tone}`} style={{ width: pct(value) }} />
      </div>
    </div>
  );
}

export function ReportsPage() {
  const report = useQuery({
    queryKey: ["reports", "hitl"],
    queryFn: api.hitlReport,
    refetchInterval: 30_000,
  });

  if (report.isLoading) return <div className="card text-sm text-slate-500">加载报表…</div>;
  if (report.isError) {
    return <div className="card text-sm text-red-600">加载失败：{(report.error as Error).message}</div>;
  }

  const data = report.data!;

  return (
    <div className="space-y-5">
      <div className="grid gap-3 sm:grid-cols-4">
        <div className="card">
          <p className="text-xs text-slate-500">复核任务总数</p>
          <p className="mt-1 text-2xl font-semibold">{data.total}</p>
        </div>
        <div className="card">
          <p className="text-xs text-slate-500">待处理</p>
          <p className="mt-1 text-2xl font-semibold">{data.pending}</p>
        </div>
        <div className="card">
          <p className="text-xs text-slate-500">人工拦截率</p>
          <p className="mt-1 text-2xl font-semibold">{pct(data.intercept_rate)}</p>
          <p className="mt-1 text-xs text-slate-500">复核数 / 学生提问数</p>
        </div>
        <div className="card">
          <p className="text-xs text-slate-500">平均处理时延</p>
          <p className="mt-1 text-2xl font-semibold">
            {data.avg_decision_seconds === null ? "—" : `${Math.round(data.avg_decision_seconds)}s`}
          </p>
          <p className="mt-1 text-xs text-slate-500">
            中位数 {data.median_decision_seconds === null ? "—" : `${Math.round(data.median_decision_seconds)}s`}
          </p>
        </div>
      </div>

      <div className="card space-y-3">
        <h2 className="text-base font-semibold">决策分布（已处理 {data.decided} 条）</h2>
        <Bar label="通过（原样发出）" value={data.approval_rate} tone="bg-emerald-500" />
        <Bar label="改写后发出" value={data.edit_rate} tone="bg-indigo-500" />
        <Bar label="人工打回" value={data.reject_rate} tone="bg-rose-500" />
        <Bar label="超时兜底" value={data.timeout_rate} tone="bg-amber-500" />
      </div>

      <div className="card space-y-2">
        <h2 className="text-base font-semibold">说明</h2>
        <p className="text-sm text-slate-500">
          拦截率 = 复核任务数 / 学生提问数；只统计可见范围内的学生（当前 {data.scope_learners} 人）。
          超时兜底指老师未在配置时限内处理，系统按「打回」下发安全模板。
        </p>
      </div>
    </div>
  );
}