import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Ban, CheckCircle, CircleAlert, Lock } from "lucide-react";
import { type FormEvent, useRef, useState } from "react";
import { ApiError, apiFetch, fieldErrors, missingScope } from "../api/client";
import { useSession } from "../api/session";
import type { UserCreate, UserOut } from "../api/types";
import {
  Button,
  Card,
  ConfirmDialog,
  EmptyState,
  ErrorState,
  ForbiddenState,
  FormField,
  PageHeader,
  Table,
  TableSkeleton,
  TBody,
  Td,
  Th,
  THead,
  Tr,
  useToast,
} from "../components/ui";
import { formatDateTime } from "../lib/format";

const USERS_KEY = ["users"];
// The API's own bounds (identity/accounts.py).
const MIN_PASSWORD = 12;
const MAX_PASSWORD = 128;

type Role = UserCreate["role"];

// What identity/roles.py grants (ADR-039).
const ROLES: Record<Role, string> = {
  user: "Submits tasks and reads policies. Their tasks can only read code.",
  worker: "Also decides approvals and reads the whole audit log. Their tasks can change code.",
  admin: "Everything a worker can do, and also manages users and sees everyone's tasks.",
};

const roleOptions = Object.keys(ROLES).map((role) => (
  <option key={role} value={role}>
    {role}
  </option>
));

function passwordError(password: string): string | undefined {
  // Code points, as the API counts them, not UTF-16 units.
  const length = [...password].length;
  if (length >= MIN_PASSWORD && length <= MAX_PASSWORD) return undefined;
  return `Use ${MIN_PASSWORD} to ${MAX_PASSWORD} characters.`;
}

function failure(text: string, error: unknown): string {
  return error instanceof ApiError ? `${text} (HTTP ${error.status})` : text;
}

function Alert({ children }: { children: string }) {
  return (
    <p role="alert" className="mt-2 flex items-center gap-2 text-sm text-danger">
      <CircleAlert size={16} strokeWidth={1.5} aria-hidden="true" />
      {children}
    </p>
  );
}

/** `now` is when the list was fetched: a render must not read the clock. */
function Status({ user, now }: { user: UserOut; now: number }) {
  const locked = user.locked_until !== null && Date.parse(user.locked_until) > now;
  const [Icon, tone, text] = user.disabled_at
    ? [Ban, "text-fg-muted", "Disabled"]
    : locked
      ? [Lock, "text-warn", `Locked until ${formatDateTime(user.locked_until)}`]
      : [CheckCircle, "text-ok", "Active"];
  return (
    <span className={`inline-flex items-center gap-1 ${tone}`}>
      <Icon size={16} strokeWidth={1.5} aria-hidden="true" />
      {text}
    </span>
  );
}

function NewUser({ onClose }: { onClose: () => void }) {
  const queryClient = useQueryClient();
  const toast = useToast();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<Role>("user");
  const [shortPassword, setShortPassword] = useState<string>();

  const create = useMutation({
    mutationFn: (body: UserCreate) => apiFetch<UserOut>("/users", { method: "POST", json: body }),
    onSuccess: () => {
      toast.show("User created.");
      void queryClient.invalidateQueries({ queryKey: USERS_KEY });
      onClose();
    },
  });

  function submit(event: FormEvent) {
    event.preventDefault();
    const problem = passwordError(password);
    setShortPassword(problem);
    if (!problem) create.mutate({ email, password, role });
  }

  const taken = create.error instanceof ApiError && create.error.status === 409;
  const errors = fieldErrors(create.error);
  if (taken) errors.email = "A user with this email already exists.";
  const failed = create.isError && !errors.email && !errors.password && !errors.role;

  return (
    <Card title="New user">
      <form onSubmit={submit} noValidate className="flex max-w-[400px] flex-col gap-3">
        <FormField label="Email" error={errors.email}>
          {(control) => (
            <input
              {...control}
              type="email"
              autoComplete="off"
              autoFocus
              value={email}
              onChange={(e) => setEmail(e.target.value)}
            />
          )}
        </FormField>
        <FormField
          label="Password"
          hint={`At least ${MIN_PASSWORD} characters.`}
          error={shortPassword ?? errors.password}
        >
          {(control) => (
            <input
              {...control}
              type="password"
              autoComplete="new-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          )}
        </FormField>
        <FormField label="Role" hint={ROLES[role]} error={errors.role}>
          {(control) => (
            <select {...control} value={role} onChange={(e) => setRole(e.target.value as Role)}>
              {roleOptions}
            </select>
          )}
        </FormField>
        {failed && <Alert>{failure("Could not create the user.", create.error)}</Alert>}
        <div className="flex gap-2">
          <Button type="submit" variant="primary" loading={create.isPending} loadingLabel="Creating…">
            Create user
          </Button>
          <Button onClick={onClose}>Cancel</Button>
        </div>
      </form>
    </Card>
  );
}

type Change =
  | { kind: "role"; user: UserOut; role: Role }
  | { kind: "disable" | "enable" | "password"; user: UserOut };

/** One confirmation per change; mounted while open, so its error and password die with it. */
function ChangeDialog({ change, onClose }: { change: Change; onClose: () => void }) {
  const queryClient = useQueryClient();
  const toast = useToast();
  const [password, setPassword] = useState("");
  const [invalid, setInvalid] = useState<string>();
  const { id, email, role } = change.user;

  const copy = {
    role: {
      title: `Change ${email} to ${change.kind === "role" ? change.role : ""}?`,
      body: change.kind === "role" ? `${ROLES[change.role]} Their current sessions end.` : "",
      confirm: "Change role",
      cancel: `Keep ${role}`,
      done: "Role changed.",
      failed: "Could not change the role.",
    },
    disable: {
      title: `Disable ${email}?`,
      body: "They are signed out and cannot sign in until enabled.",
      confirm: "Disable user",
      cancel: "Keep enabled",
      done: "User disabled.",
      failed: "Could not disable the user.",
    },
    enable: {
      title: `Enable ${email}?`,
      body: "They can sign in again.",
      confirm: "Enable user",
      cancel: "Keep disabled",
      done: "User enabled.",
      failed: "Could not enable the user.",
    },
    password: {
      title: `Reset the password of ${email}?`,
      body: "Their current sessions end and any lock is cleared.",
      confirm: "Reset password",
      cancel: "Keep current password",
      done: "Password reset.",
      failed: "Could not reset the password.",
    },
  }[change.kind];

  const apply = useMutation({
    mutationFn: () => {
      if (change.kind === "password") {
        return apiFetch(`/users/${id}/password`, { method: "POST", json: { password } });
      }
      const json = change.kind === "role" ? { role: change.role } : { disabled: change.kind === "disable" };
      return apiFetch(`/users/${id}`, { method: "PATCH", json });
    },
    onSuccess: () => {
      toast.show(copy.done);
      void queryClient.invalidateQueries({ queryKey: USERS_KEY });
      onClose();
    },
  });

  function confirm() {
    if (change.kind === "password") {
      const problem = passwordError(password);
      setInvalid(problem);
      if (problem) return;
    }
    apply.mutate();
  }

  // The only 409 of PATCH /users/{id}.
  const lastAdmin = apply.error instanceof ApiError && apply.error.status === 409;

  return (
    <ConfirmDialog
      open
      title={copy.title}
      confirmLabel={copy.confirm}
      cancelLabel={copy.cancel}
      tone={change.kind === "disable" ? "danger" : "primary"}
      busy={apply.isPending}
      onConfirm={confirm}
      onCancel={onClose}
    >
      <p>{copy.body}</p>
      {change.kind === "password" && (
        // A form only so that Enter in the field confirms.
        <form
          noValidate
          className="mt-3"
          onSubmit={(event) => {
            event.preventDefault();
            if (!apply.isPending) confirm();
          }}
        >
          <FormField label="New password" hint={`At least ${MIN_PASSWORD} characters.`} error={invalid}>
            {(control) => (
              <input
                {...control}
                type="password"
                autoComplete="new-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            )}
          </FormField>
        </form>
      )}
      {apply.isError && (
        <Alert>
          {lastAdmin ? "This is the last active admin. Promote another user first." : failure(copy.failed, apply.error)}
        </Alert>
      )}
    </ConfirmDialog>
  );
}

export function Users() {
  const { user: me } = useSession();
  const [creating, setCreating] = useState(false);
  const [change, setChange] = useState<Change>();
  const newUserRef = useRef<HTMLButtonElement>(null);
  const query = useQuery({ queryKey: USERS_KEY, queryFn: () => apiFetch<UserOut[]>("/users") });
  const status = query.error instanceof ApiError ? query.error.status : undefined;
  const users = query.data;

  function closeForm() {
    setCreating(false);
    newUserRef.current?.focus();
  }

  const newUser = (
    <Button ref={newUserRef} variant="primary" onClick={() => setCreating(true)}>
      New user
    </Button>
  );

  return (
    <div>
      <PageHeader
        title="Users"
        description="Who can sign in, and what their role lets them do."
        actions={status === 403 ? undefined : newUser}
      />

      {creating && (
        <div className="mb-4">
          <NewUser onClose={closeForm} />
        </div>
      )}

      {query.isLoading && <TableSkeleton rows={5} cols={5} />}

      {query.isError &&
        !users &&
        (status === 403 ? (
          <ForbiddenState scope={missingScope(query.error) ?? "users:manage"} />
        ) : (
          <ErrorState message="Could not load users." status={status} onRetry={() => query.refetch()} />
        ))}

      {users?.length === 0 && <EmptyState title="No users yet." description="Create one with New user." />}

      {users && users.length > 0 && (
        <Table aria-label="Users">
          <THead>
            <Tr>
              <Th>Email</Th>
              <Th>Role</Th>
              <Th>Status</Th>
              <Th>Created</Th>
              <Th>Actions</Th>
            </Tr>
          </THead>
          <TBody>
            {users.map((user) => (
              <Tr key={user.id}>
                <Td>
                  <span className="wrap-anywhere">{user.email}</span>
                  {user.id === me?.id && <span className="text-fg-muted"> (you)</span>}
                </Td>
                <Td>
                  <select
                    aria-label={`Role for ${user.email}`}
                    value={user.role}
                    onChange={(e) => setChange({ kind: "role", user, role: e.target.value as Role })}
                  >
                    {roleOptions}
                  </select>
                </Td>
                <Td>
                  <Status user={user} now={query.dataUpdatedAt} />
                </Td>
                <Td>{formatDateTime(user.created_at)}</Td>
                <Td>
                  <div className="flex gap-2">
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-label={`${user.disabled_at ? "Enable" : "Disable"} ${user.email}`}
                      onClick={() => setChange({ kind: user.disabled_at ? "enable" : "disable", user })}
                    >
                      {user.disabled_at ? "Enable" : "Disable"}
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-label={`Reset password for ${user.email}`}
                      onClick={() => setChange({ kind: "password", user })}
                    >
                      Reset password
                    </Button>
                  </div>
                </Td>
              </Tr>
            ))}
          </TBody>
        </Table>
      )}

      {change && <ChangeDialog change={change} onClose={() => setChange(undefined)} />}
    </div>
  );
}
