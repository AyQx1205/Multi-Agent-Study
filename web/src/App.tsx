import { Navigate, Route, Routes, useLocation } from "react-router-dom";

import { useAuth } from "./auth/AuthProvider";
import { Shell } from "./components/Shell";
import { AdminPage } from "./pages/Admin";
import { ChatPage } from "./pages/Chat";
import { LoginPage } from "./pages/Login";
import { MapPage } from "./pages/MapPage";
import { PracticePage } from "./pages/Practice";
import { ProgressPage } from "./pages/Progress";
import { QuizPage } from "./pages/Quiz";
import { ReportsPage } from "./pages/Reports";
import { ReviewsPage } from "./pages/Reviews";

const HOME = {
  student: "/practice",
  teacher: "/teach/reviews",
  admin: "/teach/reviews",
} as const;

function RequireAuth({ children }: { children: React.ReactNode }) {
  const { user, loading } = useAuth();
  const location = useLocation();
  if (loading) {
    return <div className="p-10 text-center text-sm text-slate-500">加载中…</div>;
  }
  if (!user) {
    return <Navigate to="/login" replace state={{ from: location.pathname }} />;
  }
  return <>{children}</>;
}

function RequireRole({
  roles,
  children,
}: {
  roles: Array<"student" | "teacher" | "admin">;
  children: React.ReactNode;
}) {
  const { user } = useAuth();
  if (!user) return null;
  if (!roles.includes(user.role)) {
    return (
      <div className="card">
        <p className="text-sm text-slate-600 dark:text-slate-300">这个页面只对特定角色开放。</p>
      </div>
    );
  }
  return <>{children}</>;
}

function Home() {
  const { user } = useAuth();
  return <Navigate to={user ? HOME[user.role] : "/login"} replace />;
}

export function App() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route
        element={
          <RequireAuth>
            <Shell />
          </RequireAuth>
        }
      >
        <Route path="/" element={<Home />} />
        <Route
          path="/practice"
          element={
            <RequireRole roles={["student"]}>
              <PracticePage />
            </RequireRole>
          }
        />
        <Route
          path="/practice/:questionId"
          element={
            <RequireRole roles={["student"]}>
              <QuizPage />
            </RequireRole>
          }
        />
        <Route
          path="/chat"
          element={
            <RequireRole roles={["student"]}>
              <ChatPage />
            </RequireRole>
          }
        />
        <Route
          path="/progress"
          element={
            <RequireRole roles={["student"]}>
              <ProgressPage />
            </RequireRole>
          }
        />
        <Route path="/map" element={<MapPage />} />
        <Route
          path="/teach/reviews"
          element={
            <RequireRole roles={["teacher", "admin"]}>
              <ReviewsPage />
            </RequireRole>
          }
        />
        <Route
          path="/teach/reports"
          element={
            <RequireRole roles={["teacher", "admin"]}>
              <ReportsPage />
            </RequireRole>
          }
        />
        <Route
          path="/admin"
          element={
            <RequireRole roles={["admin"]}>
              <AdminPage />
            </RequireRole>
          }
        />
      </Route>
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}