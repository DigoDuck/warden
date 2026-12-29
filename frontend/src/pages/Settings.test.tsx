import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { getToken, setToken } from "../api/token";
import { ToastProvider } from "../components/ui/Toast";
import { Settings } from "./Settings";

function renderSettings() {
  return render(
    <ToastProvider>
      <Settings />
    </ToastProvider>,
  );
}

describe("Settings", () => {
  afterEach(() => sessionStorage.clear());

  it("saves the trimmed token and confirms with a toast", async () => {
    renderSettings();
    await userEvent.type(screen.getByLabelText("Token"), "  abc  ");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(getToken()).toBe("abc");
    expect(screen.getByRole("status")).toHaveTextContent("Token saved for this tab.");
  });

  it("refuses an empty token next to the field", async () => {
    renderSettings();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(screen.getByLabelText("Token")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByLabelText("Token")).toHaveAccessibleDescription(/paste a token/i);
  });

  it("suggests a token with the scopes every screen reads", () => {
    renderSettings();
    expect(screen.getByText(/make user-token/)).toHaveTextContent("policies:read");
  });

  it("clears the stored token", async () => {
    setToken("abc");
    renderSettings();
    await userEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(getToken()).toBeNull();
    expect(screen.getByLabelText("Token")).toHaveValue("");
  });
});
