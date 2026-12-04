import { describe, expect, it } from "vitest";

import { drawingFinished, drawingStage } from "./drawings";

describe("drawings", () => {
  it("names each stage, and anything unknown as working", () => {
    expect(drawingStage("reading")).toBe("reading the description");
    expect(drawingStage("storing")).toBe("adding it to the library");
    expect(drawingStage("something new")).toBe("working");
  });

  it("stops polling once done or failed", () => {
    expect(drawingFinished("done")).toBe(true);
    expect(drawingFinished("failed")).toBe(true);
    expect(drawingFinished("drawing")).toBe(false);
  });
});
