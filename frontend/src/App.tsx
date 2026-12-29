import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { shouldRetry } from "./api/retry";
import { AppShell } from "./components/AppShell";
import { RequireSession, UnauthorizedRedirect } from "./components/SessionGuard";
import { ToastProvider } from "./components/ui/Toast";
import { Approvals } from "./pages/Approvals";
import { Audit } from "./pages/Audit";
import { Login } from "./pages/Login";
import { Metrics } from "./pages/Metrics";
import { NotFound } from "./pages/NotFound";
import { Policies } from "./pages/Policies";
import { Settings } from "./pages/Settings";
import { SubmitTask } from "./pages/SubmitTask";
import { TaskDetail } from "./pages/TaskDetail";
import { Tasks } from "./pages/Tasks";

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: shouldRetry } } });

export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <ToastProvider>
        <BrowserRouter>
          <UnauthorizedRedirect />
          <Routes>
            <Route path="/login" element={<Login />} />
            <Route element={<RequireSession />}>
              <Route element={<AppShell />}>
                <Route path="/" element={<Tasks />} />
                <Route path="/tasks/new" element={<SubmitTask />} />
                <Route path="/tasks/:id" element={<TaskDetail />} />
                <Route path="/approvals" element={<Approvals />} />
                <Route path="/policies" element={<Policies />} />
                <Route path="/audit" element={<Audit />} />
                <Route path="/metrics" element={<Metrics />} />
                <Route path="/settings" element={<Settings />} />
                <Route path="*" element={<NotFound />} />
              </Route>
            </Route>
          </Routes>
        </BrowserRouter>
      </ToastProvider>
    </QueryClientProvider>
  );
}
