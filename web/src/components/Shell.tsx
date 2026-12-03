import { useEffect } from "react";
import { NavLink, Outlet, useNavigate } from "react-router-dom";

import { useAuth } from "../auth/AuthProvider";
import { startRealtime, stopRealtime } from "../realtime/socket";

const NAV = {
  student: [
    { to: "/practice", label: "练习" },
    { to: "/chat", label: "问老师" },
    { to: "/progress", label: "我的进度" },
    { to: "/map", label: "知识地图" },
  ],
  teacher: [
    { to: "/teach/reviews", label: "复核队列" },
    { to: "/teach/reports", label: "运行报表" },
    { to: "/map", label: "知识地图" },
  ],
  admin: [
    { to: "/teach/reviews", label: "复核队列" },
    { to: "/teach/reports", label: "运行报表" },
    { to: "/admin", label: "用户与班级" },
    { to: "/map", label: "知识地图" },
  ],
} as const;

export function Shell() {
  const { user, logout } = useAuth();
  const navigate = useNavigate();
  const items = user ? NAV[user.role] : [];

  useEffect(() => {
    startRealtime();
    return () => stopRealtime();
  }, []);

  return (
    <div className="mx-auto flex min-h-full max-w-6xl flex-col gap-6 px-4 py-6">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-baseline gap-3">
          <span className="text-lg font-semibold">自适应练习</span>
          <span className="text-xs text-slate-500">
            {user?.display_name} · {user?.role === "student" ? "学生" : user?.role === "teacher" ? "教师" : "管理员"}
          </span>
        </div>
        <nav className="flex flex-wrap items-center gap-1">
          {items.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              className={({ isActive }) =>
                `rounded-lg px-3 py-1.5 text-sm ${
                  isActive
                    ? "bg-indigo-600 text-white"
                    : "text-slate-600 hover:bg-slate-200 dark:text-slate-300 dark:hover:bg-slate-800"
                }`
              }
            >
              {item.label}
            </NavLink>
          ))}
          <button
            type="button"
            className="ml-2 rounded-lg px-3 py-1.5 text-sm text-slate-500 hover:underline"
            onClick={async () => {
              await logout();
              navigate("/login", { replace: true });
            }}
          >
            退出
          </button>
        </nav>
      </header>
      <main className="flex-1">
        <Outlet />
      </main>
    </div>
  );
}