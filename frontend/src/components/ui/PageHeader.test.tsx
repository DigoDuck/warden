import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { PageHeader } from "./PageHeader";

describe("PageHeader", () => {
  it("renders the h1, description and actions, and names the document", () => {
    const { unmount } = render(
      <PageHeader title="Metrics" description="Cost and outcomes" actions={<button type="button">Export</button>} />,
    );
    expect(screen.getByRole("heading", { level: 1, name: "Metrics" })).toBeInTheDocument();
    expect(screen.getByText("Cost and outcomes")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Export" })).toBeInTheDocument();
    expect(document.title).toBe("Metrics · Warden");
    // A page without a PageHeader must not inherit the previous screen's title.
    unmount();
    expect(document.title).toBe("Warden");
  });

  it("accepts a document title that differs from the h1", () => {
    render(<PageHeader title="Fix the flaky test in the payments module" documentTitle="Task" />);
    expect(document.title).toBe("Task · Warden");
  });
});
