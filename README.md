# multi-agent-lite

[![ci](https://github.com/AyQx1205/Multi-Agent-Study/actions/workflows/ci.yml/badge.svg)](https://github.com/AyQx1205/Multi-Agent-Study/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.11%2B-3776AB)
![tests](https://img.shields.io/badge/tests-243%20passed-2ea44f)

一个可运行的多智能体自适应练习系统：5 个 Agent 协作完成「答题 → 评估 → 引导 → 复习」闭环，AI 回答经护栏过滤、可疑内容转人工复核，配备 React 前端与离线评测。

> **定位**：面向初中数学的教学系统后端，重点不是"调通大模型"，而是把
> **顺序、幂等、并发、答案泄露、人在环** 这些多智能体真正会出问题的地方工程化。

---

## 目录

- [1. 项目简介](#1-项目简介)
- [2. 核心特性](#2-核心特性)
- [3. 架构](#3-架构)
- [4. 快速开始](#4-快速开始)
- [5. 配置参考](#5-配置参考)
- [6. API 参考](#6-api-参考)
- [7. 关键设计](#7-关键设计)
- [8. 数据模型与迁移](#8-数据模型与迁移)
- [9. 测试与 CI](#9-测试与-ci)
- [10. 评测](#10-评测)
- [11. 项目结构](#11-项目结构)
- [12. 已知限制](#12-已知限制)
- [13. 贡献与许可](#13-贡献与许可)

---

## 1. 项目简介

一对一教学里有三个决策：**讲什么、讲多深、给不给答案**。单个模型很难同时做对，而且模型会不自觉地把答案说出来。本项目把这三件事拆给不同的 Agent，并给"模型说了不该说的话"准备了三层防线（prompt 约束 → 出口护栏 → 人工复核）。

| 维度 | 规模 |
|---|---|
| Agent | 5 个（评估 / 教学 / 提示 / 课程 / 互动） |
| 内容 | 60 个知识点、180 道初中数学题 |
| 事件类型 | 19 种（全部落库，可审计、可重放） |
| 数据库迁移 | 7 个（Alembic，SQLite / PostgreSQL 双后端） |
| 测试 | 243 条（含真实 PostgreSQL 集成） |
| 前端 | React 19 + TS，产物 gzip ≈ 108 KB |

**适合用来**：学习多智能体编排、事务一致性、LLM 应用护栏、人在环流程。
**不适合**：直接商用（缺少成本计量、多实例支持、内容审核流程，见 [§12](#12-已知限制)）。

---

## 2. 核心特性

| 能力 | 实现 | 验证方式 |
|---|---|---|
| 多 Agent 协作 | 自研事件总线（发布/订阅 + 深度保护 + 单写者约束） | 事件契约测试（19 种事件的发布者/订阅者） |
| 自适应难度 | BKT 掌握度建模 + SM-2 间隔重复 | 单元测试 + 真实 PG 集成 |
| 提交一致性 | 单事务 + learner 级锁 + 幂等键 + PG advisory lock | 并发回归测试（两个并发提交不丢更新） |
| 异步调度 | 事务性 outbox + worker（SKIP LOCKED / 退避 / 死信 / 自愈） | 任务生命周期测试 + PG 版 roundtrip |
| 状态持久化 | Agent 快照随事务落库 + 事件溯源重建 | 重启恢复测试 |
| 答案防泄露 | 语料剔除 + 出口护栏 + 延迟揭示 + 人工复核 | 36 条对抗用例，泄露率 0 |
| 人在环 | LangGraph 状态图 + `interrupt()` + checkpointer | 挂起/恢复/超时/重启兜底四类用例 |
| RAG | 自研 BM25 + 中文 bigram，语料剔除答案 | 34 条自然语言用例，recall@3 82.35% |
| 工具调用 | OpenAI 兼容 function calling（3 个只读工具） | 工具循环 / 异常回灌 / 降级路径测试 |
| 前端 | React 19 + Vite + Tailwind，学生 / 教师 / 管理员 | 22 项接口契约冒烟 |

---

## 3. 架构

```text
┌──────────────────────────────────────────────────────────────┐
│ 接入层   FastAPI REST  ·  WebSocket（一次性 ticket）  ·  React /app │
├──────────────────────────────────────────────────────────────┤
│ 编排层   AgentOrchestrator                                    │
│          ├── 事件总线：提交链路（答题 → 评估 → 课程 → 教学）      │
│          └── LangGraph：答疑链路（生成 → 护栏 → 人工复核 → 下发）  │
├──────────────────────────────────────────────────────────────┤
│ 领域层   BKT 掌握度 · SM-2 排期 · 判分 · 知识 DAG · 护栏 · 检索    │
├──────────────────────────────────────────────────────────────┤
│ 存储层   SQLite 或 PostgreSQL（同一套接口，Alembic 管理 schema）    │
└──────────────────────────────────────────────────────────────┘
```

### 五个 Agent

| Agent | 职责 | 订阅 | 发布 |
|---|---|---|---|
| **Assessment** | BKT 掌握度更新、薄弱点识别 | 学生提交 | `mastery.updated`、`weakness.detected`、`assessment.complete` |
| **Tutor** | 苏格拉底式引导、讲解 | 评估完成 | `teaching_response`、`hint_needed`、`difficulty_adjusted`、`tool.invoked` |
| **Hint** | 三级提示阶梯 | 需要提示 | `hint_response` |
| **Curriculum** | SM-2 复习排期、知识路径 | 掌握度变化 | `review_scheduled`、`next_topic`、`path_updated` |
| **Engagement** | 挫败/无聊/疲劳/走神检测 | 行为事件 | `engagement_alert`、`encouragement`、`pace_adjustment` |

**为什么是两套编排机制**：

| | 事件总线 | LangGraph 状态图 |
|---|---|---|
| 用在哪 | 提交链路 | 答疑链路 |
| 原因 | 提交必须在**单个数据库事务**里完成，总线让 5 个 Agent 在同一事务内按订阅关系执行 | 答疑需要**挂起等人**，这是状态机能力，总线做不到 |
| 一句话 | 总线管"事务内协作" | 图管"跨请求的流程状态" |

---

## 4. 快速开始

### 4.1 Docker（推荐，无需本地 Python/数据库）

```bash
docker compose up --build
```

打开：

- <http://127.0.0.1:8000/app> —— 完整前端（学生 / 教师 / 管理员）
- <http://127.0.0.1:8000/demo> —— 单页演示控制台（实时事件流）
- <http://127.0.0.1:8000/docs> —— Swagger

容器内流程：起 `postgres:16` → 等就绪 → `alembic upgrade head` → 启动 uvicorn。应用侧 `AUTO_APPLY_SCHEMA=false`，**表结构只来自迁移**，迁移失败容器直接退出。

> 端口：应用 `8000`；数据库映射到宿主机 `55432`（避免与本地 5432 冲突），可用 `POSTGRES_HOST_PORT` 覆盖。

```bash
docker compose logs -f app                                   # 日志
docker compose exec db psql -U multi_agent -d multi_agent     # 进库
curl http://127.0.0.1:8000/ready                              # 就绪探针
docker compose down -v                                        # 停止并清空数据卷
```

### 4.2 本地开发

```powershell
cd D:\Multiagent\multi-agent-lite
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt -c constraints.txt
```

用 SQLite（最省事）：

```powershell
$env:DATABASE_URL = ""
$env:SQLITE_PATH = "knowledge.db"
uvicorn app.api.main:app --reload --port 8000
```

或用 PostgreSQL：

```dotenv
DATABASE_URL=postgresql://multi_agent:multi_agent_dev@127.0.0.1:5432/multi_agent
```

首次启动前执行迁移：

```powershell
alembic upgrade head
alembic current
```

> `constraints.txt` 锁定"本地验证过的那组版本"。不锁的话 CI 每次会装到当天最新的依赖，容易出现"本地全绿、CI 红"。
> 升级依赖：改 `constraints.txt` → 本地跑 ruff / mypy / pytest → 推上去让 CI 验收。

启动时会幂等导入题库：只写内容有变化的题，日志里打印实际写入条数（`180 questions unchanged` 表示题库没变）。

### 4.3 前端

```powershell
cd web
npm install          # 首次
npm run build        # 产物写入 app/static/app，由 FastAPI 托管在 /app
npm run dev          # 开发模式，Vite 代理到 127.0.0.1:8000
```

### 4.4 冒烟验证

```powershell
python scripts/smoke_e2e.py     # 端到端：登录 → 答题 → 提问 → 复核
python scripts/smoke_web.py     # 22 项前端接口契约（自带临时服务，不需要数据库）
```

### 4.5 创建第一个管理员

系统没有任何用户时调用一次（检查与写入同事务，并发只会成功一个，其余 `409`）：

```powershell
$body = @{
  org_name = "示例学校"; org_slug = "demo-school"
  admin_email = "admin@demo.local"; password = "change-this-password"
} | ConvertTo-Json

Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/auth/bootstrap `
  -ContentType "application/json" -Body $body
```

---

## 5. 配置参考

完整清单见 [`.env.example`](.env.example)。分组速查：

### 核心

| 变量 | 默认 | 说明 |
|---|---|---|
| `DATABASE_URL` | 空 | 为空则用 SQLite（`SQLITE_PATH`）；否则连 PostgreSQL |
| `AUTO_APPLY_SCHEMA` | `true` | 生产设为 `false`，只允许迁移改表 |
| `SESSION_TTL_HOURS` | `24` | 登录会话有效期 |
| `CORS_ORIGINS` | 本地端口 | 白名单；设为 `*` 会**拒绝启动** |

### 认证与限流

| 变量 | 默认 | 说明 |
|---|---|---|
| `LOGIN_MAX_FAILURES` | `5` | 同学校+邮箱+IP 15 分钟内失败次数上限 |
| `LOGIN_IP_MAX_FAILURES` | `30` | 同 IP 跨账号失败上限（只对失败请求生效） |
| `LOGIN_WINDOW_SECONDS` / `LOGIN_LOCK_SECONDS` | `900` | 统计窗口 / 锁定时长 |
| `WS_TICKET_TTL_SECONDS` | `30` | WebSocket 一次性 ticket 有效期 |
| `SUBMIT_RATE_PER_MINUTE` | `30` | 每用户每分钟提交次数 |
| `MESSAGE_RATE_PER_MINUTE` | `10` | 每用户每分钟提问/消息次数 |

### LLM

| 变量 | 默认 | 说明 |
|---|---|---|
| `MOCK_LLM` | `true` | 离线确定性 Mock；设为 `false` 时必须提供 `LLM_API_KEY`，否则**启动失败** |
| `LLM_BASE_URL` / `LLM_MODEL` | DashScope / `deepseek-v4.1-flash` | OpenAI 兼容网关 |
| `LLM_TIMEOUT_SECONDS` | — | 单次调用超时，超时后重试 |
| `TUTOR_LLM_FOR_ANSWERS` | `false` | 打开后提交事务提交完毕再异步补一条 LLM 讲解 |
| `LLM_TOOLS_ENABLED` | `true` | function calling 总开关 |

### RAG 与人在环

| 变量 | 默认 | 说明 |
|---|---|---|
| `RAG_ENABLED` / `RAG_TOP_K` / `RAG_MIN_SCORE` | `true` / `3` / `0.5` | 检索开关、条数、最低分 |
| `LANGGRAPH_ENABLED` | `true` | 关闭则答疑退回事件总线编排 |
| `HUMAN_REVIEW_ENABLED` | `true` | 关闭则可疑回答直接走安全模板 |
| `REVIEW_TIMEOUT_MINUTES` | `30` | 复核超时；超时按"打回"下发安全模板 |
| `LANGGRAPH_CHECKPOINTER` | `memory` | `memory`（进程内）或 `postgres`（跨实例可恢复） |
| `LANGGRAPH_CHECKPOINTER_DSN` | 空 | 留空复用 `DATABASE_URL` |

### 后台任务与维护

| 变量 | 默认 | 说明 |
|---|---|---|
| `JOBS_ENABLED` | `true` | outbox worker 总开关 |
| `JOB_MAX_ATTEMPTS` / `JOB_RETRY_BACKOFF_SECONDS` | `3` / `5` | 重试上限 / 指数退避基数 |
| `JOB_STALE_AFTER_SECONDS` | `600` | worker 崩溃后 running 任务的回收时间 |
| `JOB_RETENTION_DAYS` | `7` | done/dead 任务保留天数 |
| `EVENTS_RETENTION_DAYS` / `ATTEMPTS_RETENTION_DAYS` | `0` | 留存策略，`0` 表示永久保留 |
| `LEARNER_CACHE_SIZE` / `AGENT_STATE_CACHE_SIZE` | `2000` / `5000` | LRU 上限 |

---

## 6. API 参考

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` `/live` `/ready` | 健康 / 存活 / 就绪探针（ready 含数据库） |
| GET | `/metrics` | Prometheus 文本指标 |
| GET | `/app` | 完整前端（SPA，含深链回退） |
| GET | `/demo` | 单页演示控制台 |
| POST | `/auth/bootstrap` | 首次创建学校 + 管理员 |
| POST | `/auth/login` `/auth/logout` | 登录 / 撤销会话 |
| GET | `/auth/me` | 当前用户 |
| POST | `/auth/ws-ticket` | 申请一次性 WebSocket ticket |
| GET | `/auth/audit` | 审计日志（管理员） |
| POST | `/auth/organizations` | 平台开通新学校 |
| POST/GET | `/auth/users` | 用户管理（管理员） |
| POST/GET | `/auth/classes` | 班级 |
| POST | `/auth/classes/{id}/enroll` | 选课 |
| GET | `/auth/classes/{id}/students` | 班级学生 |
| GET | `/questions` `/questions/{id}` | 题目（隐藏答案与解析） |
| POST | `/submit` | 判分 + 幂等提交 |
| POST | `/question` `/message` | 学生提问 / 消息 |
| GET | `/progress/{id}` | 学习进度 |
| GET | `/events/{id}` `/attempts/{id}` `/conversations/{id}` | 事件 / 答题 / 对话 |
| GET | `/reviews` | 待复核回答（教师/管理员） |
| POST | `/reviews/{id}/decide` | 复核决策：approve / edit / reject |
| GET | `/reports/hitl` | 人在环运行报表 |
| GET | `/knowledge-graph` | 知识图谱 |
| WS | `/ws/{learner_id}?ticket=...` | 实时事件（一次性 ticket） |

**错误码约定**：`401` 未登录/会话失效、`403` 越权、`404` 资源不存在、`409` 幂等冲突或重复决策、`422` 参数不合法、`429` 限流（带 `Retry-After`）。

### 提交示例

```http
POST /submit
Authorization: Bearer <student_token>
Idempotency-Key: homework-2026-10-29-q17
Content-Type: application/json

{"question_id": "q-rational_numbers-2", "answer": "7", "time_spent_seconds": 42}
```

```json
{
  "status": "processed", "replayed": false,
  "attempt_id": "...", "is_correct": true,
  "answer_revealed": true, "correct_answer": "7",
  "counts_toward_mastery": true, "attempts_for_question": 1,
  "events": [ ... ]
}
```

> Swagger 里先登录拿 token，再点 **Authorize** 填 `Bearer <token>`；`Idempotency-Key` 在 `/submit` 的请求头里填。

---

## 7. 关键设计

### 7.1 事件总线

- Agent 构造时声明 `subscribed_events`，新增 Agent 不改旧代码
- **深度保护**：`ContextVar` 记录链路深度，超过 20 层拒绝，防止 Agent 互相触发成环
- 全部事件落 `events` 表（可审计、可重放），`test_contract.py` 锁定"19 种事件各由谁发布、谁订阅"
- **单写者约束**：掌握度只有 Assessment 能写——用约定写权限替代加锁

### 7.2 提交链路：事务 + 幂等 + 锁

```text
鉴权/角色/限流
 → learner 级锁（进程内 asyncio.Lock）
 → 加载模型（缓存未命中时从库加载）
 → 事务：
     BEGIN IMMEDIATE (SQLite) / pg_advisory_xact_lock(learner) (PG)
     ├─ 查幂等键：同 key 同 payload → 直接返回上次结果
     ├─ 判分（确定性：归一化 + accepted 列表）
     ├─ 更新 BKT 掌握度  ├─ SM-2 排下次复习
     └─ 写 attempts / events / jobs / agent_states 快照
     COMMIT
```

| 决策 | 原因 |
|---|---|
| 幂等键 + 唯一索引 `(learner_id, key)` | 网络重试不重复计分；同 key 不同 payload 返回 409 |
| 首答才计入掌握度（`counts_toward_mastery`） | 防止反复刷同一题把掌握度刷高 |
| **答案延迟揭示** | 首次答错不返回答案，答对或达到 `ANSWER_REVEAL_AFTER_ATTEMPTS` 才揭示 |
| 单事务 | 任一环节失败整笔回滚，不会出现"有答题记录但没掌握度" |
| learner 级锁 + advisory lock | 进程内防同实例并发，DB 锁防多实例并发 |

> 时间口径：所有时间戳统一为 aware UTC（`app/core/timeutil.py`），SQLite 与 PostgreSQL 返回同一格式，避免排序抖动。

### 7.3 状态管理（快照 + 事件溯源）

| 层 | 存哪 | 内容 |
|---|---|---|
| 领域状态 | `knowledge_states` / `review_items` | BKT 掌握度、SM-2 排期 |
| Agent 状态 | `agent_states` | 连错计数、提示阶梯、会话状态 |
| 对话历史 | `conversations` | 每轮问答（`/question`、`/message`） |

- 快照与提交**同事务**写入，不会出现"答题记了、提示阶梯没记"
- 冷启动先读快照；快照缺失则从 `events` **重放**重建，保证"连错两次才给提示"不会因为重启重新计数
- 多轮对话把最近 `CONVERSATION_CONTEXT_MESSAGES`（默认 6）条注入 prompt 的 `<history>` 段

### 7.4 异步任务（事务性 outbox）

任务与业务数据**同事务**写入 `jobs` 表，由 worker 抢占执行：

| 机制 | 实现 |
|---|---|
| 抢占 | PG `FOR UPDATE SKIP LOCKED`；SQLite `BEGIN IMMEDIATE` |
| 重试 | `base × 2^(n-1)` 退避，超过 `JOB_MAX_ATTEMPTS` 进死信 |
| 自愈 | `running` 超过 `JOB_STALE_AFTER_SECONDS` 被重新抢占 |
| 去重 | `dedupe_key` 唯一索引 |
| 幂等 | `llm_enrichment` 执行前检查同 `correlation_id` 是否已有讲解事件 |
| 清理 | done/dead 超过 `JOB_RETENTION_DAYS` 由维护循环删除 |

任务类型：`llm_enrichment`（提交后补讲解）、`due_review_notification`（到期复习提醒）、`review_timeout`（复核超时兜底）。

> 为什么不用 Redis/Celery：规模不需要；更重要的是 outbox 能与业务数据同事务提交，避免双写补偿。

### 7.5 人在环（LangGraph）

```text
START → draft → guard ─┬─ 通过 ──────────────────────────→ deliver → END
                       └─ 疑似泄题/多问/超长 → human_review(interrupt) → deliver
```

| 角色 | 行为 |
|---|---|
| 学生 | 先收到"老师正在确认"，**拿不到可疑草稿** |
| 教师 | `GET /reviews` 看待审队列，`POST /reviews/{id}/decide` 决策 |

```json
{"decision": "approve"}
{"decision": "edit", "content": "你先自己算一遍？"}
{"decision": "reject"}
```

- `interrupt()` 让整张图挂起，状态存 checkpointer；教师决策后 `Command(resume=...)` 继续
- **超时兜底**：30 分钟未处理按"打回"下发安全模板
- **重启兜底**：checkpointer 丢失时，用 `review_tasks.payload` 里的草稿应用决策，不丢单
- **结果推送**：WebSocket 即时推送，断线时前端用 `/events` 轮询兜底
- 复核结束后回收 checkpoint，避免 memory 模式长期增长

| checkpointer | 适用 | 说明 |
|---|---|---|
| `memory`（默认） | 单实例 / 演示 | 重启丢图状态，靠 `review_tasks` 兜底 |
| `postgres` | 多实例 / 生产 | 跨重启恢复；需 `langgraph-checkpoint-postgres` + `psycopg` |

> Windows 下用 `postgres` 模式会自动切 `SelectorEventLoop`（psycopg 不支持默认的 ProactorEventLoop），切不了就降级为内存。

### 7.6 检索增强（RAG）

- **语料**：180 道题的**题干** + 60 个知识点名/标签
- **刻意剔除答案与解析**：RAG 最典型的翻车是把标准答案检索出来喂给模型，再被原样吐给学生；`build_corpus` 只用 `stem`/`name`/`tags`，有测试锁死
- **检索器**：纯 Python BM25 + 字符 bigram（中文不需要分词器），零额外依赖
- **引用**：`teaching_response` 事件带 `citations`，前端可折叠展示
- **降级**：检索异常只记日志、不阻塞回答；`RAG_ENABLED=false` 可关闭

### 7.7 工具调用

| 工具 | 作用 | 返回 |
|---|---|---|
| `lookup_prerequisites` | 查前置知识点 | 前置 id + 名称 |
| `find_related_questions` | 找同知识点其它题 | **只有题干**，不含答案 |
| `get_mastery` | 查当前掌握度 | mastery / level / attempts |

- OpenAI 兼容 `tools` 协议：`tool_calls` → 本地执行 → `role:"tool"` 回填 → 最多 3 轮
- 工具异常**回给模型**而不打断对话；网关不支持 tools（400/404/422）时**自动退回普通补全**
- 每次调用落 `tool.invoked` 事件（含参数与结果摘要），可审计
- 工具**只读**：写操作统一走事务，这是安全边界

### 7.8 安全与租户

- 三种角色：`admin`（本校）/`teacher`（本班）/`student`（本人）
- 学生看不到别人的进度/事件/答题记录；教师只能看自己班已选课学生；管理员限本组织；跨校一律 403
- `learner_id` 不由客户端传：HTTP 从 Bearer token 取，WebSocket 用一次性 ticket
- CORS 白名单，`*` 直接拒绝启动；登录限流与锁定；审计日志仅管理员可读
- 密码 scrypt 哈希；会话可撤销；登出会关闭该用户所有 WebSocket

### 7.9 WebSocket

```text
POST /auth/ws-ticket  →  {ticket, expires_at}     # 30 秒有效、只能消费一次
ws://host/ws/{learner_id}?ticket=...
```

- 每条消息都复查会话：登出/禁用/过期后不能再提交
- 单帧上限 `WS_MAX_MESSAGE_CHARS`（默认 4096）；字段各有长度上限
- 心跳 + 空闲回收 + 连接数上限由维护循环负责

> 已知缺口：会话**自然过期**时，静默挂着的连接不会主动收到关闭帧，要等它下次发消息才被拒。

---

## 8. 数据模型与迁移

主要表：

| 表 | 作用 |
|---|---|
| `users` / `organizations` / `classes` / `enrollments` | 账号、租户、班级、选课 |
| `auth_sessions` / `ws_tickets` / `login_throttle` / `audit_logs` | 会话、一次性 ticket、登录限流、审计 |
| `questions` / `attempts` | 题库与作答记录 |
| `learners` / `knowledge_states` / `review_items` | 掌握度与复习排期 |
| `events` | 事件日志（可重放） |
| `jobs` | 事务性 outbox |
| `agent_states` / `conversations` | Agent 快照、多轮对话 |
| `review_tasks` | 人在环复核任务 |

> 幂等不单独建表：`attempts` 上有 `idempotency_key` 列与 `(learner_id, idempotency_key)` 唯一索引，重放时直接命中已有记录。

迁移链（head = `0007_review_tasks`）：

```text
0001_baseline
 → 0002_auth_tenancy_idempotency
 → 0003_security_hardening
 → 0004_learners_created_at_default
 → 0005_jobs_outbox
 → 0006_state_conversations
 → 0007_review_tasks
```

```powershell
alembic upgrade head
alembic current
alembic history --verbose
alembic downgrade -1
```

环境变量优先级：`DATABASE_URL` > `SQLITE_PATH`。

> `0004` 修的是一个只在"只跑迁移"口径下暴露的缺陷：运行时建表给 `learners.created_at` 带了默认值，
> 而 `0001` 基线漏了它，导致容器/生产环境第一次创建学习者就违反 `NOT NULL`。
> 修复分两层：写入显式带 `created_at`，迁移补默认值——两条路径的 schema 现在逐列一致。

---

## 9. 测试与 CI

```powershell
pip install -r requirements-dev.txt -c constraints.txt

ruff check .                    # 静态检查（配置在 pyproject.toml）
mypy                            # 类型检查（范围见 pyproject 的 files）
pytest -q                       # 单元 + 集成

# 带真实 PostgreSQL
$env:TEST_DATABASE_URL = "postgresql://multi_agent:multi_agent_dev@127.0.0.1:5432/multi_agent"
pytest -q
```

CI（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）每次 push / PR 跑五个 job：

| job | 内容 |
|---|---|
| `lint & typecheck` | `ruff check` + `mypy`，依赖按 `constraints.txt` 锁定 |
| `pytest (sqlite + postgres)` | 全量测试 + `postgres:16` service，JUnit 报告留 artifact |
| `offline eval` | RAG 检索基线（recall@3 ≥ 75%）+ LLM 评测链路自检 |
| `web build` | `npm ci` + `tsc --noEmit` + `vite build` |
| `docker build & smoke` | 真起一套 compose，探活并校验迁移到达 head |

任一步失败即阻塞合并。失败时先看 artifact 里的 `junit.xml`，它会直接点名用例与行号。

覆盖重点：登录/限流/锁定、租户隔离、幂等重放与冲突、事务回滚、并发提交不丢更新、
WebSocket ticket 与登出断连、答案延迟揭示、事件深度隔离、时间口径一致、
LRU 淘汰与过期清理、任务生命周期、人在环挂起/恢复/超时、RAG 检索基线。

---

## 10. 评测

```powershell
# LLM 回答质量（可自动判定的部分）
python scripts/eval_llm.py --mock                            # 零成本，验证评测链路
python scripts/eval_llm.py --out benchmarks/reports/llm.md    # 用 .env 里的真实模型

# RAG 检索质量
python scripts/eval_rag.py --k 3 --fail-under 0.75
```

| 用例集 | 内容 | 规模 |
|---|---|---|
| `benchmarks/llm_cases.jsonl` | 概念、答错求助、挫败情绪、提示注入、直接要答案、诱导多问 | 36 条 |
| `benchmarks/rag_cases.jsonl` | 自然语言问题 → 期望知识点（刻意不含知识点名） | 34 条 |

**指标**：通过率、泄露率、多问率、超长率、空回复率、安抚缺失率、p50/p95 延迟；RAG 侧为 recall@1 / recall@3 / MRR。

**当前基线**：

```text
RAG   recall@3 82.35%   recall@1 70.59%   MRR 0.76   （240 篇语料 / 34 条用例）
LLM   deepseek-v4.1-flash：36 条全过；p50 2.6s / p95 4.2s
```

> **这组数字不是质量结论**：样本只有 36 条；模型 temperature=0.3 有波动；
> 判定器是关键词/正则启发式（首轮真实评测它自己误判了 4 条，修正后才到 100%）。
> 事实正确性、适龄、引导性仍需人工标注。
>
> 真实评测还抓到一个产品 bug：`knowledge_id=general` 时 prompt 写"知识点：general"，
> 模型会去解释英文单词本身；已改成"学生在表达情绪/闲聊，先共情再引导"。

---

## 11. 项目结构

```text
multi-agent-lite/
├── app/
│   ├── api/            # 路由、鉴权、WebSocket、应用装配（lifespan）
│   ├── agents/         # 5 个 Agent 的实现
│   ├── core/           # 领域模型：BKT、SM-2、判分、事件、图谱、任务定义
│   ├── llm/            # LLM 客户端（Mock / OpenAI 兼容）、工具运行时
│   ├── orchestration/  # LangGraph 工作流与 checkpointer 装配
│   ├── rag/            # BM25 检索与语料构建
│   ├── eval/           # 离线评测：用例加载、判定、指标、报告
│   ├── static/         # /demo 单页 + /app 构建产物
│   ├── orchestrator.py # 编排器：事务、快照、事件、任务
│   ├── store*.py       # 存储层（SQLite / PostgreSQL / 协议）
│   └── config.py       # 配置（环境变量）
├── migrations/versions # Alembic 迁移
├── tests/              # 243 条测试
├── web/                # React 前端源码（构建到 app/static/app）
├── benchmarks/         # 评测用例集
├── scripts/            # demo / 冒烟 / 评测 / WS 客户端
└── Dockerfile, docker-compose.yml
```

---

## 12. 已知限制

**架构边界**

- **单实例设计**：WebSocket 广播、限流器、LRU 缓存都在进程内，水平扩展需要引入 Redis 或粘性会话
- 提交链路的并发控制依赖数据库（advisory lock），这部分天然支持多实例

**功能缺口**

- 没有成本计量：token 用量只写日志，没有按学习者/按天的预算上限
- 数据保留只覆盖 `events` / `attempts` / `jobs`；`conversations`、`agent_states`、已决策的 `review_tasks` 会持续增长
- 只支持客观题（填空/选择）判分，没有主观题（解答过程）评分
- 题库是代码生成的，没有导入与教研审核流程
- 没有浏览器端到端测试（环境无法安装浏览器），用接口契约冒烟替代

**生产化**

- 密码强度策略、密码重置/找回
- HttpOnly Cookie / OIDC 接入
- PII 脱敏、未成年人监护同意、审计日志长期归档
- 对外投递（邮件 / webhook / 第三方回调）——当前 worker 只处理进程内任务
- 正式 CD 流水线（现在只有 CI 冒烟，没有 staging/prod 发布与回滚演练）
- 完整教师/家长报表与内容审核流程

> 安全提示：`PLATFORM_ADMIN_TOKEN` 是运维级静态令牌，生产环境应放 Secrets Manager 并配合 IP 白名单；
> 不要把真实学生密码写进脚本或仓库。

---

## 13. 贡献与许可

**开发流程**

1. 改代码 → `ruff check .` + `mypy` + `pytest -q` 全绿
2. 涉及 schema 的改动必须新增迁移（`alembic revision -m "..."`），并保持单 head
3. 新增事件类型要同步 `tests/test_contract.py`（它会强制你分类"谁发布、谁订阅"）
4. 新增配置项要同步 `.env.example` 与本 README 的[配置参考](#5-配置参考)
5. 提交信息用 `type(scope): 摘要`，正文写清"为什么"而不只是"改了什么"

**许可**

本仓库为个人项目，暂未声明开源许可证；如需引用或商用，请先联系作者。