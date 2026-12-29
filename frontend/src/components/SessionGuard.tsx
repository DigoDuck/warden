import { useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";
import { Navigate, Outlet, useLocation, useNavigate } from "react-router-dom";
import { ApiError, onUnauthorized } from "../api/client";
import { loginPath, useSession } from "../api/session";
import { clearToken, getToken } from "../api/token";
import { ErrorState, TableSkeleton } from "./ui";

/** Wires the 401 handler (apiFetch and the SSE stream) to the router. Renders nothing. */
export function UnauthorizedRedirect() {
  const navigate = useNavigate();
  const location = useLocation();
  const queryClient = useQueryClient();

  useEffect(() => {
    onUnauthorized(() => {
      clearToken();
      // A wrong password is a 401 too: /login handles its own.
      if (location.pathname === "/login") return;
      queryClient.clear();
      navigate(loginPath(location, "expired"), { replace: true });
    });
  }, [location, navigate, queryClient]);

  return null;
}

/** Parent route of everything inside the shell: nothing renders, or polls, without a session. */
export function RequireSession() {
  const location = useLocation();
  const { user, query } = useSession();

  if (!getToken()) return <Navigate to={loginPath(location)} replace />;
  if (user) return <Outlet />;

  return (
    <main className="p-6">
      {query.isError ? (
        <ErrorState
          message="Could not load your session."
          status={query.error instanceof ApiError ? query.error.status : undefined}
          onRetry={() => query.refetch()}
        />
      ) : (
        <TableSkeleton rows={6} cols={4} />
      )}
    </main>
  );
}
