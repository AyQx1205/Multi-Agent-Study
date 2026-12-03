/** 后端接口的响应形状（与 app/api/routes.py 对齐；改动时同步这里） */

export type Role = "student" | "teacher" | "admin";

export interface User {
  id: string;
  org_id: string;
  email: string;
  display_name: string;
  role: Role;
  is_active: boolean;
}

export interface LoginResponse {
  access_token: string;
  token_type: string;
  expires_at: string;
  user: User;
}

export type QuestionType = "fill" | "choice";

export interface Question {
  id: string;
  knowledge_id: string;
  grade: number;
  type: QuestionType;
  stem: string;
  options: string[];
  difficulty: number;
}

export interface ApiEvent {
  type: string;
  source: string;
  data: Record<string, unknown>;
  timestamp: string;
  correlation_id?: string | null;
}

export interface SubmitResponse {
  status: "processed" | "replayed";
  replayed: boolean;
  attempt_id: string;
  question_id: string;
  knowledge_id: string;
  is_correct: boolean;
  correct_answer: string | null;
  explanation: string;
  answer_revealed: boolean;
  attempts_for_question: number;
  counts_toward_mastery: boolean;
  events: ApiEvent[];
  correlation_id: string | null;
}

export interface KnowledgeNode {
  id: string;
  name: string;
  grade: number;
  difficulty: number;
  prerequisites: string[];
  tags: string[];
}

export interface KnowledgeGraph {
  subject: string;
  nodes: KnowledgeNode[];
  learning_order: string[];
}

export interface MasteryPoint {
  id: string;
  mastery: number;
}

export interface ProgressResponse {
  learner_id: string;
  status?: "no_data";
  progress?: {
    total_attempts?: number;
    correct_rate?: number;
    coverage?: number;
    [key: string]: unknown;
  };
  weak_points?: MasteryPoint[];
  strong_points?: MasteryPoint[];
}

export interface Citation {
  id?: string;
  kind?: string;
  knowledge_id?: string;
  title?: string;
  score?: number;
  text?: string;
}

export interface ReviewTask {
  id: string;
  learner_id: string;
  kind: string;
  status: "pending" | "approved" | "edited" | "rejected" | "timeout";
  question: string | null;
  knowledge_id: string | null;
  draft: string | null;
  reason: string | null;
  citations: Citation[];
  created_at: string;
  decided_at: string | null;
  decided_by: string | null;
  decision: string | null;
  final_content: string | null;
}

export interface HitlReport {
  scope_learners: number;
  total: number;
  pending: number;
  decided: number;
  by_status: Record<string, number>;
  approval_rate: number;
  edit_rate: number;
  reject_rate: number;
  timeout_rate: number;
  student_turns: number;
  intercept_rate: number;
  avg_decision_seconds: number | null;
  median_decision_seconds: number | null;
}

export interface ConversationItem {
  role: "student" | "tutor";
  content: string;
  created_at: string;
}

export interface QuestionList {
  count: number;
  items: Question[];
}