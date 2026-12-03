import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { api } from "../api/endpoints";

export function AdminPage() {
  const queryClient = useQueryClient();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [role, setRole] = useState<"student" | "teacher">("student");
  const [className, setClassName] = useState("");
  const [classCode, setClassCode] = useState("");
  const [message, setMessage] = useState<string | null>(null);

  const users = useQuery({ queryKey: ["users"], queryFn: api.users });
  const classes = useQuery({ queryKey: ["classes"], queryFn: api.classes });

  const createUser = useMutation({
    mutationFn: () =>
      api.createUser({ email: email.trim(), password, display_name: displayName.trim(), role }),
    onSuccess: async (user) => {
      setMessage(`已创建用户 ${user.display_name}`);
      setEmail("");
      setPassword("");
      setDisplayName("");
      await queryClient.invalidateQueries({ queryKey: ["users"] });
    },
    onError: (error) => setMessage(`创建失败：${(error as Error).message}`),
  });

  const createClass = useMutation({
    mutationFn: () => api.createClass({ name: className.trim(), code: classCode.trim() }),
    onSuccess: async (created) => {
      setMessage(`已创建班级 ${created.name}`);
      setClassName("");
      setClassCode("");
      await queryClient.invalidateQueries({ queryKey: ["classes"] });
    },
    onError: (error) => setMessage(`创建失败：${(error as Error).message}`),
  });

  return (
    <div className="space-y-5">
      {message && (
        <div className="card border-l-4 border-l-indigo-500 text-sm">{message}</div>
      )}

      <div className="grid gap-4 lg:grid-cols-2">
        <div className="card space-y-3">
          <h2 className="text-base font-semibold">新建用户</h2>
          <div>
            <label className="label" htmlFor="u-name">
              姓名
            </label>
            <input
              id="u-name"
              className="input"
              value={displayName}
              onChange={(event) => setDisplayName(event.target.value)}
            />
          </div>
          <div>
            <label className="label" htmlFor="u-email">
              邮箱
            </label>
            <input
              id="u-email"
              className="input"
              type="email"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
            />
          </div>
          <div>
            <label className="label" htmlFor="u-pass">
              初始密码
            </label>
            <input
              id="u-pass"
              className="input"
              type="password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
            />
          </div>
          <div>
            <label className="label" htmlFor="u-role">
              角色
            </label>
            <select
              id="u-role"
              className="input"
              value={role}
              onChange={(event) => setRole(event.target.value as "student" | "teacher")}
            >
              <option value="student">学生</option>
              <option value="teacher">教师</option>
            </select>
          </div>
          <button
            className="btn-primary"
            disabled={createUser.isPending || !email || !password || !displayName}
            onClick={() => createUser.mutate()}
          >
            创建
          </button>
        </div>

        <div className="card space-y-3">
          <h2 className="text-base font-semibold">新建班级</h2>
          <div>
            <label className="label" htmlFor="c-name">
              班级名称
            </label>
            <input
              id="c-name"
              className="input"
              value={className}
              onChange={(event) => setClassName(event.target.value)}
            />
          </div>
          <div>
            <label className="label" htmlFor="c-code">
              班级代号
            </label>
            <input
              id="c-code"
              className="input"
              value={classCode}
              onChange={(event) => setClassCode(event.target.value)}
              placeholder="class-7a"
            />
          </div>
          <button
            className="btn-primary"
            disabled={createClass.isPending || !className.trim() || !classCode.trim()}
            onClick={() => createClass.mutate()}
          >
            创建
          </button>

          <div className="pt-2">
            <p className="text-xs text-slate-500">现有班级</p>
            <ul className="mt-1 space-y-1 text-sm">
              {(classes.data?.items ?? []).map((item) => (
                <li key={item.id}>
                  {item.name} <span className="text-xs text-slate-500">{item.id}</span>
                </li>
              ))}
              {(classes.data?.items.length ?? 0) === 0 && (
                <li className="text-slate-500">还没有班级</li>
              )}
            </ul>
          </div>
        </div>
      </div>

      <div className="card">
        <h2 className="text-base font-semibold">用户（{users.data?.count ?? 0}）</h2>
        <div className="mt-3 overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="text-left text-xs text-slate-500">
              <tr>
                <th className="py-2">姓名</th>
                <th className="py-2">邮箱</th>
                <th className="py-2">角色</th>
                <th className="py-2">状态</th>
              </tr>
            </thead>
            <tbody>
              {(users.data?.items ?? []).map((user) => (
                <tr key={user.id} className="border-t border-slate-200 dark:border-slate-800">
                  <td className="py-2">{user.display_name}</td>
                  <td className="py-2 text-slate-500">{user.email}</td>
                  <td className="py-2">{user.role}</td>
                  <td className="py-2">{user.is_active ? "启用" : "停用"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}