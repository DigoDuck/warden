import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";
import "@testing-library/jest-dom/vitest";

// vite.config.ts does not enable Vitest's `globals`, so Testing Library's own
// auto-cleanup (which only fires when it detects a global `afterEach`) never runs on
// its own; wired up by hand here instead, once, for every test file.
afterEach(() => {
  cleanup();
});

// jsdom has no showModal()/close(); ConfirmDialog only needs the `open` attribute toggled.
HTMLDialogElement.prototype.showModal ??= function (this: HTMLDialogElement) {
  this.setAttribute("open", "");
};
HTMLDialogElement.prototype.close ??= function (this: HTMLDialogElement) {
  this.removeAttribute("open");
};
