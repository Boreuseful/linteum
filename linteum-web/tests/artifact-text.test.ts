import { describe, expect, it } from "vitest";
import { decodeArtifactText, looksBinary } from "../src/ui/overlays/artifactText";

it("decodes base64 artifact chunks as UTF-8 text", () => {
  expect(decodeArtifactText([btoa("## Summary"), btoa("\n- item")]))
    .toBe("## Summary\n- item");
  expect(looksBinary(new Uint8Array([0, 1, 2]))).toBe(true);
  expect(looksBinary(new TextEncoder().encode("hello"))).toBe(false);
});
