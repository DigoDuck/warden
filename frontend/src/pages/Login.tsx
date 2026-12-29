import { useMutation, useQueryClient } from "@tanstack/react-query";
import { CircleAlert } from "lucide-react";
import { type FormEvent, useRef, useState } from "react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { ApiError, apiFetch, fieldErrors } from "../api/client";
import { safeNext, SESSION_KEY, useSession } from "../api/session";
import { getToken, setToken } from "../api/token";
import type { LoginIn, LoginOut } from "../api/types";
import { Button, FormField, PageHeader, TableSkeleton } from "../components/ui";

export function Login() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [params] = useSearchParams();
  const next = safeNext(params.get("next"));
  const { user, query } = useSession();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const passwordRef = useRef<HTMLInputElement>(null);

  const login = useMutation({
    mutationFn: (body: LoginIn) => apiFetch<LoginOut>("/auth/login", { method: "POST", json: body }),
    onSuccess: (session) => {
      setToken(session.token);
      // Nothing cached for whoever used this tab before may survive into this session.
      queryClient.clear();
      queryClient.setQueryData(SESSION_KEY, session.user);
      navigate(next, { replace: true });
    },
    onError: (error) => {
      if (error instanceof ApiError && error.status === 401) {
        setPassword("");
        passwordRef.current?.focus();
      }
    },
  });

  if (getToken() && user) return <Navigate to={next} replace />;

  function submit(event: FormEvent) {
    event.preventDefault();
    login.mutate({ email, password });
  }

  const status = login.error instanceof ApiError ? login.error.status : undefined;
  const errors = fieldErrors(login.error);
  const message =
    status === 401
      ? // Deliberately vague, like the API: it never says whether the account exists or is locked.
        "Email or password is incorrect, or there were too many attempts. Wait a minute and try again."
      : login.isError && !errors.email && !errors.password
        ? "Could not reach the server. Try again."
        : undefined;

  return (
    <main className="mx-auto flex min-h-screen w-full max-w-[400px] flex-col justify-center p-6">
      <p className="mb-6 text-lg font-semibold">Warden</p>
      <PageHeader title="Sign in" />
      {query.isLoading ? (
        <TableSkeleton rows={3} cols={1} />
      ) : (
        <>
          {params.get("reason") === "expired" && (
            <p role="status" className="mb-3 text-sm text-fg-muted">
              Your session ended. Sign in again.
            </p>
          )}
          <form onSubmit={submit} noValidate className="flex flex-col gap-3">
            <FormField label="Email" error={errors.email}>
              {(control) => (
                <input
                  {...control}
                  type="email"
                  autoComplete="username"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                />
              )}
            </FormField>
            <FormField label="Password" error={errors.password}>
              {(control) => (
                <input
                  {...control}
                  ref={passwordRef}
                  type="password"
                  autoComplete="current-password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                />
              )}
            </FormField>
            {message && (
              <p role="alert" className="flex items-start gap-2 text-sm text-danger">
                <CircleAlert size={16} strokeWidth={1.5} aria-hidden="true" className="mt-0.5 shrink-0" />
                {message}
              </p>
            )}
            <Button type="submit" variant="primary" loading={login.isPending} loadingLabel="Signing in…">
              Sign in
            </Button>
          </form>
        </>
      )}
    </main>
  );
}
