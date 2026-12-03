import { request } from "./client";
import type {
  ApiEvent,
  ConversationItem,
  HitlReport,
  KnowledgeGraph,
  LoginResponse,
  ProgressResponse,
  Question,
  QuestionList,
  ReviewTask,
  SubmitResponse,
  User,
} from "./types";

export const api = {
  login: (email: string, password: string, orgSlug: string) =>
    request<LoginResponse>("/auth/login", {
      method: "POST",
      body: { email, password, org_slug: orgSlug },
    }),

  me: () => request<User>("/auth/me"),

  logout: () => request<{ status: string }>("/auth/logout", { method: "POST" }),

  wsTicket: () =>
    request<{ ticket: string; expires_at: string }>("/auth/ws-ticket", {
      method: "POST",
    }),

  questions: (params: { knowledgeId?: string; grade?: number; limit?: number }) => {
    const search = new URLSearchParams();
    if (params.knowledgeId) search.set("knowledge_id", params.knowledgeId);
    if (params.grade) search.set("grade", String(params.grade));
    search.set("limit", String(params.limit ?? 20));
    return request<QuestionList>(`/questions?${search.toString()}`);
  },

  question: (id: string) => request<Question>(`/questions/${encodeURIComponent(id)}`),

  submit: (body: { question_id: string; answer: string; time_spent_seconds: number }, key: string) =>
    request<SubmitResponse>("/submit", {
      method: "POST",
      body,
      headers: { "Idempotency-Key": key },
    }),

  ask: (knowledgeId: string, question: string) =>
    request<{ learner_id: string; events: unknown[] }>("/question", {
      method: "POST",
      body: { knowledge_id: knowledgeId, question },
    }),

  message: (knowledgeId: string, message: string) =>
    request<{ learner_id: string; events: unknown[] }>("/message", {
      method: "POST",
      body: { knowledge_id: knowledgeId, message },
    }),

  progress: (learnerId: string) =>
    request<ProgressResponse>(`/progress/${encodeURIComponent(learnerId)}`),

  events: (learnerId: string, limit = 50) =>
    request<{ learner_id: string; events: ApiEvent[] }>(
      `/events/${encodeURIComponent(learnerId)}?limit=${limit}`,
    ),

  conversations: (learnerId: string, limit = 30) =>
    request<{ learner_id: string; count: number; items: ConversationItem[] }>(
      `/conversations/${encodeURIComponent(learnerId)}?limit=${limit}`,
    ),

  graph: () => request<KnowledgeGraph>("/knowledge-graph"),

  reviews: (status = "pending", limit = 50) =>
    request<{ count: number; items: ReviewTask[] }>(
      `/reviews?status=${status}&limit=${limit}`,
    ),

  decide: (taskId: string, decision: "approve" | "edit" | "reject", content?: string) =>
    request<{ review_id: string; status: string; final_content: string }>(
      `/reviews/${encodeURIComponent(taskId)}/decide`,
      { method: "POST", body: { decision, ...(content ? { content } : {}) } },
    ),

  hitlReport: () => request<HitlReport>("/reports/hitl"),

  users: () => request<{ count: number; items: User[] }>("/auth/users"),

  createUser: (body: {
    email: string;
    password: string;
    display_name: string;
    role: "student" | "teacher";
  }) => request<User>("/auth/users", { method: "POST", body }),

  classes: () =>
    request<{ count: number; items: Array<{ id: string; name: string; code: string }> }>(
      "/auth/classes",
    ),

  createClass: (body: { name: string; code: string }) =>
    request<{ id: string; name: string; code: string }>("/auth/classes", {
      method: "POST",
      body,
    }),

  enroll: (classId: string, userId: string) =>
    request<{ status: string }>(`/auth/classes/${encodeURIComponent(classId)}/enroll`, {
      method: "POST",
      body: { user_id: userId },
    }),

  classStudents: (classId: string) =>
    request<{ count: number; items: User[] }>(
      `/auth/classes/${encodeURIComponent(classId)}/students`,
    ),

  audit: () => request<{ count: number; items: unknown[] }>("/auth/audit"),
};