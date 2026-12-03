import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";

import { api } from "../api/endpoints";
import type { KnowledgeNode } from "../api/types";
import { useAuth } from "../auth/AuthProvider";

const NODE_W = 150;
const NODE_H = 40;
const COL_W = 240;
const ROW_H = 74;

function colorFor(mastery: number | undefined): string {
  if (mastery === undefined) return "#cbd5e1";
  if (mastery >= 0.8) return "#059669";
  if (mastery >= 0.5) return "#4f46e5";
  if (mastery > 0) return "#d97706";
  return "#94a3b8";
}

export function MapPage() {
  const { user } = useAuth();
  const [selected, setSelected] = useState<KnowledgeNode | null>(null);

  const graph = useQuery({ queryKey: ["graph"], queryFn: api.graph, staleTime: 10 * 60_000 });
  const progress = useQuery({
    queryKey: ["progress", user?.id],
    queryFn: () => api.progress(user!.id),
    enabled: Boolean(user?.id),
    retry: false,
  });

  const mastery = useMemo(() => {
    const map = new Map<string, number>();
    const data = progress.data;
    if (!data) return map;
    [...(data.weak_points ?? []), ...(data.strong_points ?? [])].forEach((point) =>
      map.set(point.id, point.mastery),
    );
    return map;
  }, [progress.data]);

  const layout = useMemo(() => {
    const nodes = graph.data?.nodes ?? [];
    const order = graph.data?.learning_order ?? [];
    const grades = [...new Set(nodes.map((node) => node.grade))].sort((a, b) => a - b);
    const rank = new Map(order.map((id, index) => [id, index]));

    const positions = new Map<string, { x: number; y: number }>();
    const rowByGrade = new Map<number, number>();
    const sorted = [...nodes].sort(
      (a, b) => (rank.get(a.id) ?? 0) - (rank.get(b.id) ?? 0),
    );
    sorted.forEach((node) => {
      const column = grades.indexOf(node.grade);
      const row = rowByGrade.get(node.grade) ?? 0;
      rowByGrade.set(node.grade, row + 1);
      positions.set(node.id, {
        x: 40 + Math.max(column, 0) * COL_W,
        y: 40 + row * ROW_H,
      });
    });
    return { nodes, grades, positions };
  }, [graph.data]);

  if (graph.isLoading) return <div className="card text-sm text-slate-500">加载知识地图…</div>;
  if (graph.isError) {
    return <div className="card text-sm text-red-600">加载失败：{(graph.error as Error).message}</div>;
  }

  const { nodes, grades, positions } = layout;
  const height = Math.max(
    240,
    ...nodes.map((node) => (positions.get(node.id)?.y ?? 0) + NODE_H + 40),
  );
  const width = Math.max(600, 80 + grades.length * COL_W);

  return (
    <div className="space-y-4">
      <div className="card">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-base font-semibold">知识地图</h2>
          <div className="flex flex-wrap items-center gap-3 text-xs text-slate-500">
            <span className="flex items-center gap-1">
              <i className="inline-block h-2.5 w-2.5 rounded-full" style={{ background: "#94a3b8" }} />
              未开始
            </span>
            <span className="flex items-center gap-1">
              <i className="inline-block h-2.5 w-2.5 rounded-full" style={{ background: "#d97706" }} />
              学习中
            </span>
            <span className="flex items-center gap-1">
              <i className="inline-block h-2.5 w-2.5 rounded-full" style={{ background: "#4f46e5" }} />
              较熟练
            </span>
            <span className="flex items-center gap-1">
              <i className="inline-block h-2.5 w-2.5 rounded-full" style={{ background: "#059669" }} />
              已掌握
            </span>
          </div>
        </div>
      </div>

      <div className="grid gap-4 lg:grid-cols-[1fr_280px]">
        <div className="card overflow-auto p-2">
          <svg width={width} height={height} role="img" aria-label="知识点依赖图">
            {nodes.map((node) => {
              const from = positions.get(node.id);
              if (!from) return null;
              return node.prerequisites.map((prerequisite) => {
                const to = positions.get(prerequisite);
                if (!to) return null;
                return (
                  <line
                    key={`${node.id}-${prerequisite}`}
                    x1={to.x + NODE_W}
                    y1={to.y + NODE_H / 2}
                    x2={from.x}
                    y2={from.y + NODE_H / 2}
                    stroke="#cbd5e1"
                    strokeWidth={1}
                    strokeDasharray="4 3"
                  />
                );
              });
            })}
            {nodes.map((node) => {
              const position = positions.get(node.id);
              if (!position) return null;
              const value = mastery.get(node.id);
              const fill = colorFor(value);
              const isSelected = selected?.id === node.id;
              return (
                <g
                  key={node.id}
                  transform={`translate(${position.x}, ${position.y})`}
                  onClick={() => setSelected(node)}
                  className="cursor-pointer"
                >
                  <rect
                    width={NODE_W}
                    height={NODE_H}
                    rx={10}
                    fill={fill}
                    opacity={isSelected ? 1 : 0.85}
                    stroke={isSelected ? "#0f172a" : "transparent"}
                    strokeWidth={2}
                  />
                  <text
                    x={NODE_W / 2}
                    y={NODE_H / 2 + 4}
                    textAnchor="middle"
                    fontSize={12}
                    fill="#fff"
                  >
                    {node.name.length > 12 ? `${node.name.slice(0, 12)}…` : node.name}
                  </text>
                </g>
              );
            })}
          </svg>
        </div>

        <div className="card h-fit">
          {!selected ? (
            <p className="text-sm text-slate-500">点一个知识点看详情。</p>
          ) : (
            <div className="space-y-3">
              <h3 className="text-base font-semibold">{selected.name}</h3>
              <p className="text-xs text-slate-500">
                {selected.id} · {selected.grade} 年级 · 难度 {selected.difficulty}
              </p>
              <div>
                <p className="text-xs text-slate-500">掌握度</p>
                <p className="text-lg font-semibold">
                  {mastery.has(selected.id) ? `${Math.round((mastery.get(selected.id) ?? 0) * 100)}%` : "未开始"}
                </p>
              </div>
              <div>
                <p className="text-xs text-slate-500">前置知识</p>
                {selected.prerequisites.length === 0 ? (
                  <p className="text-sm text-slate-500">无（可以从这里开始）</p>
                ) : (
                  <ul className="mt-1 space-y-1 text-sm">
                    {selected.prerequisites.map((id) => (
                      <li key={id}>{id}</li>
                    ))}
                  </ul>
                )}
              </div>
              {user?.role === "student" && (
                <Link className="btn-primary w-full" to={`/practice?kp=${encodeURIComponent(selected.id)}`}>
                  练这个知识点
                </Link>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}