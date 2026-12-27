import { type FormEvent, useState } from "react";
import { clearToken, getToken, setToken } from "../api/token";
import { Button, CodeBlock, FormField, PageHeader, useToast } from "../components/ui";

const TOKEN_COMMAND =
  'make user-token email=you@example.com scopes="tasks:write tasks:read audit:read approvals:read approvals:decide policies:read" role=worker';

export function Settings() {
  const [token, setTokenValue] = useState(getToken() ?? "");
  const [error, setError] = useState<string>();
  const toast = useToast();

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = token.trim();
    if (!trimmed) {
      setError("Paste a token before saving.");
      return;
    }
    // sessionStorage, not localStorage: a hand-pasted dev token lives only as long as this
    // tab (frontend/README.md).
    setToken(trimmed);
    toast.show("Token saved for this tab.");
  }

  function handleClear() {
    clearToken();
    setTokenValue("");
    setError(undefined);
    toast.show("Token cleared.");
  }

  return (
    <div className="max-w-[720px]">
      <PageHeader title="Settings" />
      <p className="mb-2 max-w-[72ch]">
        There is no <code className="font-mono text-xs">/auth/login</code> yet. Generate a token in the backend
        and paste it below. Without <code className="font-mono text-xs">role=worker</code> that user's tasks can
        only read the repository: the policy lets code change only when someone with that role asks.
      </p>
      <CodeBlock>{TOKEN_COMMAND}</CodeBlock>
      <form onSubmit={handleSubmit} noValidate className="mt-4 flex max-w-[72ch] flex-col gap-3">
        <FormField label="Token" error={error}>
          {(control) => (
            <input
              {...control}
              type="password"
              autoComplete="off"
              value={token}
              onChange={(event) => {
                setTokenValue(event.target.value);
                setError(undefined);
              }}
            />
          )}
        </FormField>
        <div className="flex gap-2">
          <Button type="submit" variant="primary">
            Save
          </Button>
          <Button onClick={handleClear}>Clear</Button>
        </div>
      </form>
    </div>
  );
}
