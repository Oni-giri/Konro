// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { TableBox } from "./TableBox";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let mounted: Root | null = null;

async function unmount() {
  const root = mounted;
  mounted = null;
  if (root) await act(async () => root.unmount());
}

afterEach(async () => {
  try {
    await unmount();
  } finally {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  }
});

async function table() {
  const host = document.createElement("div");
  const root = createRoot(host);
  mounted = root;
  await act(async () => root.render(<TableBox label="Results"><tbody /></TableBox>));
  const box = host.querySelector<HTMLElement>('[role="region"]')!;
  const width = vi.fn(() => 682);
  Object.defineProperties(box, {
    clientWidth: { get: width },
    scrollWidth: { value: 716 },
  });
  return { box, width };
}

it("keeps the tab stop in sync on viewport changes even if the table observer misses one", async () => {
  const disconnect = vi.fn();
  const observe = vi.fn();
  let notify!: () => void;
  vi.stubGlobal("ResizeObserver", class {
    constructor(check: () => void) { notify = check; }
    disconnect = disconnect;
    observe = observe;
  });
  const { box, width } = await table();
  expect(observe).toHaveBeenCalledWith(box);
  expect(observe).toHaveBeenCalledWith(box.querySelector("table"));
  expect(box.hasAttribute("tabindex")).toBe(false);

  const resize = () => act(async () => {
    window.dispatchEvent(new Event("resize"));
    await new Promise<void>((resolve) => window.requestAnimationFrame(() => resolve()));
  });
  await resize();
  expect(box.getAttribute("tabindex")).toBe("0");
  width.mockReturnValue(715); // One pixel of layout rounding is not a scrollable table.
  await resize();
  expect(box.hasAttribute("tabindex")).toBe(false);

  // The container can also shrink without any viewport change.
  width.mockReturnValue(682);
  await act(async () => notify());
  expect(box.getAttribute("tabindex")).toBe("0");
  await unmount();
  expect(disconnect).toHaveBeenCalled();
  width.mockClear();
  await resize();
  expect(width).not.toHaveBeenCalled();
});

it("coalesces window resizes and cancels the last frame on unmount without a ResizeObserver", async () => {
  vi.stubGlobal("ResizeObserver", undefined);
  const schedule = vi.spyOn(window, "requestAnimationFrame").mockReturnValue(0);
  const cancel = vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => {});
  await table();
  window.dispatchEvent(new Event("resize"));
  window.dispatchEvent(new Event("resize"));
  expect(schedule).toHaveBeenCalledTimes(1);
  await unmount();
  expect(cancel).toHaveBeenCalledWith(0);
});
