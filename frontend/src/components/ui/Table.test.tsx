import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Table, TBody, Td, Th, THead, Tr } from "./Table";

describe("Table", () => {
  it("renders column headers, and allows a row header", () => {
    render(
      <Table aria-label="Numbers">
        <THead>
          <Tr>
            <Th>Name</Th>
            <Th align="right">Value</Th>
          </Tr>
        </THead>
        <TBody>
          <Tr>
            <Th scope="row">Latency</Th>
            <Td align="right" mono>
              12s
            </Td>
          </Tr>
        </TBody>
      </Table>,
    );
    expect(screen.getByRole("table", { name: "Numbers" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Value" })).toHaveAttribute("scope", "col");
    expect(screen.getByRole("rowheader", { name: "Latency" })).toHaveAttribute("scope", "row");
    expect(screen.getByRole("cell", { name: "12s" })).toBeInTheDocument();
  });
});
