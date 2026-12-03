import { useState } from "react";
import { useNavigate } from "react-router-dom";

import { useAuth } from "../auth/AuthProvider";

const HOME = {
  student: "/practice",
  teacher: "/teach/reviews",
  admin: "/teach/reviews",
} as const;

export function LoginPage() {
  const { login } = useAuth();
  const navigate = useNavigate();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [orgSlug, setOrgSlug] = useState(
    () => localStorage.getItem("ma.orgSlug") ?? "demo",
  );
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const user = await login(email.trim(), password, orgSlug.trim());
      localStorage.setItem("ma.orgSlug", orgSlug.trim());
      navigate(HOME[user.role], { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : "登录失败");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mx-auto flex min-h-full max-w-md flex-col justify-center px-4 py-16">
      <div className="card">
        <h1 className="text-xl font-semibold">自适应练习</h1>
        <p className="mt-1 text-sm text-slate-500">
          多智能体驱动的练习系统 · 练习 / 答疑 / 教师复核
        </p>

        <form className="mt-6 space-y-4" onSubmit={onSubmit}>
          <div>
            <label className="label" htmlFor="email">
              邮箱
            </label>
            <input
              id="email"
              className="input"
              type="email"
              autoComplete="username"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              required
            />
          </div>
          <div>
            <label className="label" htmlFor="password">
              密码
            </label>
            <input
              id="password"
              className="input"
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              required
            />
          </div>
          <details className="text-sm" open>
            <summary className="cursor-pointer text-slate-500">组织标识（org_slug）</summary>
            <input
              className="input mt-2"
              value={orgSlug}
              onChange={(event) => setOrgSlug(event.target.value)}
              placeholder="demo"
              required
            />
          </details>

          {error && <p className="text-sm text-red-600">{error}</p>}

          <button className="btn-primary w-full" type="submit" disabled={busy}>
            {busy ? "登录中…" : "登录"}
          </button>
        </form>
      </div>
      <p className="mt-4 text-center text-xs text-slate-500">
        还没有账号？请联系老师或管理员开通。
      </p>
    </div>
  );
}