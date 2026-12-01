import { describe, expect, it, vi } from "vitest";
import { focusOnMount } from "./focus";

describe("focusOnMount", () => {
  it("focuses the element as it appears", () => {
    const element = { focus: vi.fn() } as unknown as HTMLElement;
    focusOnMount(element);
    expect(element.focus).toHaveBeenCalledOnce();
  });

  it("does nothing as the element goes away", () => {
    expect(() => focusOnMount(null)).not.toThrow();
  });
});
