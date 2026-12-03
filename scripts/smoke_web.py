"""前端契约冒烟：按 web/ 的调用方式逐个打接口。

自带服务器：用临时 SQLite + MockLLM 起一个独立进程，跑完自动关掉，
不会污染 `.env` 里配置的 PostgreSQL，也不需要手动准备账号。

    python scripts/smoke_web.py

注意：PowerShell 里 `$env:DATABASE_URL=''` 会**删除**变量，
`.env` 的值反而会被加载；所以这里用 Python 显式把空字符串放进环境变量。
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
OK: list[str] = []
FAIL: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    (OK if condition else FAIL).append(name)
    print(f"{'✓' if condition else '✗'} {name}{(' — ' + detail[:160]) if detail and not condition else ''}")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def start_server() -> tuple[subprocess.Popen[bytes], str, str]:
    port = free_port()
    db_path = Path(tempfile.gettempdir()) / f"smoke-web-{os.getpid()}-{int(time.time())}.db"
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": "",  # 显式空字符串 → 走 SQLite
            "SQLITE_PATH": str(db_path),
            "MOCK_LLM": "true",
            "LLM_API_KEY": "",
            "JOBS_ENABLED": "false",
            "PYTHONPATH": str(ROOT),
        }
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.api.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                return process, base, str(db_path)
        except Exception:
            time.sleep(0.3)
    process.terminate()
    raise RuntimeError("server did not become ready in 30s")


def run_checks(base: str) -> None:
    client = httpx.Client(base_url=base, timeout=30)

    # 1) 静态资源与 SPA 回退
    index = client.get("/app")
    check("GET /app 返回 HTML", index.status_code == 200 and '<div id="root">' in index.text)
    deep = client.get("/app/practice/whatever")
    check("前端深链回退到 index.html", deep.status_code == 200 and "root" in deep.text)
    assets = [part for part in index.text.split('"') if part.startswith("/app/assets/")]
    if assets:
        check(f"静态资源可访问 {assets[0][:36]}…", client.get(assets[0]).status_code == 200)

    # 2) 引导 + 登录（前端登录框字段：org_slug / email / password）
    boot = client.post(
        "/auth/bootstrap",
        json={
            "org_name": "演示学校",
            "org_slug": "demo",
            "admin_email": "admin@demo.school",
            "password": "AdminPass123",
            "display_name": "管理员",
        },
    )
    check("POST /auth/bootstrap", boot.status_code in (200, 201), boot.text)
    login = client.post(
        "/auth/login",
        json={"org_slug": "demo", "email": "admin@demo.school", "password": "AdminPass123"},
    )
    check("POST /auth/login（管理员）", login.status_code == 200, login.text)
    if login.status_code != 200:
        return
    admin_h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    check("GET /auth/me", client.get("/auth/me", headers=admin_h).status_code == 200)

    # 3) 建学生并登录
    created = client.post(
        "/auth/users",
        headers=admin_h,
        json={
            "email": "stu@demo.school",
            "password": "StudentPass123",
            "display_name": "小明",
            "role": "student",
        },
    )
    check("POST /auth/users（建学生）", created.status_code in (200, 201), created.text)
    if created.status_code not in (200, 201):
        return
    student_id = created.json()["id"]

    slogin = client.post(
        "/auth/login",
        json={"org_slug": "demo", "email": "stu@demo.school", "password": "StudentPass123"},
    )
    check("POST /auth/login（学生）", slogin.status_code == 200, slogin.text)
    if slogin.status_code != 200:
        return
    stu_h = {"Authorization": f"Bearer {slogin.json()['access_token']}"}

    # 4) 图谱 / 题目 / 提交（含幂等重放）
    graph = client.get("/knowledge-graph", headers=stu_h)
    check("GET /knowledge-graph", graph.status_code == 200 and len(graph.json()["nodes"]) > 0)
    node_id = graph.json()["nodes"][0]["id"]

    questions = client.get("/questions?limit=3", headers=stu_h)
    check("GET /questions", questions.status_code == 200 and questions.json()["count"] > 0)
    question = questions.json()["items"][0]

    detail = client.get(f"/questions/{question['id']}", headers=stu_h)
    check("GET /questions/{id}", detail.status_code == 200 and bool(detail.json().get("stem")))

    key = "smoke-key-1"
    body = {"question_id": question["id"], "answer": "0", "time_spent_seconds": 5}
    first = client.post("/submit", headers={**stu_h, "Idempotency-Key": key}, json=body)
    check("POST /submit", first.status_code == 200, first.text)
    payload = first.json() if first.status_code == 200 else {}
    check(
        "submit 响应含前端依赖字段",
        {"is_correct", "answer_revealed", "events", "attempts_for_question"} <= set(payload),
    )

    replay = client.post("/submit", headers={**stu_h, "Idempotency-Key": key}, json=body)
    check(
        "同 key 重放被去重",
        replay.status_code == 200 and replay.json().get("replayed") is True,
    )

    # 5) 答疑 / 会话 / 进度 / 事件
    asked = client.post(
        "/question",
        headers=stu_h,
        json={"knowledge_id": node_id, "question": "这一步为什么这么算？"},
    )
    check("POST /question", asked.status_code == 200 and bool(asked.json().get("events")), asked.text)

    check("GET /conversations", client.get(f"/conversations/{student_id}", headers=stu_h).status_code == 200)
    progress = client.get(f"/progress/{student_id}", headers=stu_h)
    check(
        "GET /progress",
        progress.status_code == 200 and progress.json().get("learner_id") == student_id,
    )
    check("GET /events", client.get(f"/events/{student_id}?limit=10", headers=stu_h).status_code == 200)

    # 6) 教师端：复核队列 + 报表
    reviews = client.get("/reviews?status=pending&limit=20", headers=admin_h)
    check("GET /reviews", reviews.status_code == 200 and "items" in reviews.json())
    report = client.get("/reports/hitl", headers=admin_h)
    check(
        "GET /reports/hitl",
        report.status_code == 200 and "intercept_rate" in report.json(),
        report.text,
    )

    # 7) 权限与实时通道
    check("学生访问 /reviews 返回 403", client.get("/reviews", headers=stu_h).status_code == 403)
    ticket = client.post("/auth/ws-ticket", headers=stu_h)
    check(
        "POST /auth/ws-ticket",
        ticket.status_code in (200, 201) and "ticket" in ticket.json(),
    )

    client.close()


def main() -> int:
    print("启动临时服务（SQLite + MockLLM）…")
    process, base, db_path = start_server()
    print(f"  {base}  db={db_path}\n")
    try:
        run_checks(base)
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            process.kill()
        # Windows 上 SQLite 文件可能还被句柄占用，删不掉就留着（系统临时目录会自动清）
        try:
            Path(db_path).unlink(missing_ok=True)
        except OSError:
            pass

    print(f"\n通过 {len(OK)} / 失败 {len(FAIL)}")
    if FAIL:
        print("失败项：" + "、".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
