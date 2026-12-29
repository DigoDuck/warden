import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useEffect } from "react";
import { BrowserRouter, Route, Routes, useNavigate } from "react-router-dom";
import { onUnauthorized } from "./api/client";
import { shouldRetry } from "./api/retry";
import { AppShell } from "./components/AppShell";
import { ToastProvider } from "./components/ui/Toast";
import { Approvals } from "./pages/Approvals";
import { Audit } from "./pages/Audit";
import { Metrics } from "./pages/Metrics";
import { NotFound } from "./pages/NotFound";
import { Policies } from "./pages/Policies";
import { Settings } from "./pages/Settings";
import { SubmitTask } from "./pages/SubmitTask";
import { TaskDetail } from "./pages/TaskDetail";
import { Tasks } from "./pages/Tasks";

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: shouldRetry } } });

/** Wires apiFetch's 401 handler to the router; must render inside BrowserRouter to use
 * useNavigate. Renders nothing itself. */
function UnauthorizedRedirect() {
  const navigate = useNavigate();
  useEffect(() => {
    onUnauthorized(() => navigate("/settings"));
  }, [navigate]);
  return null;
}

export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <ToastProvider>
        <BrowserRouter>
          <UnauthorizedRedirect />
          <Routes>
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
          </Routes>
        </BrowserRouter>
      </ToastProvider>
    </QueryClientProvider>
  );
}
