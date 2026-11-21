import { describe, expect, it } from "vitest";

// Every <iframe> in the app shows generated or fetched HTML. Unsandboxed, a srcDoc frame shares the page's origin and
// so the signed-in session in localStorage. The rule: sandbox="" (no allow-same-origin, no allow-scripts).
const sources = import.meta.glob(["./**/*.{ts,tsx}", "!./**/*.test.{ts,tsx}"], {
  query: "?raw",
  import: "default",
  eager: true,
}) as Record<string, string>;

const frames = Object.entries(sources).flatMap(([file, text]) =>
  [...text.matchAll(/<iframe\s[^>]*>/gs)].map((match) => [file, match[0]] as const),
);

describe("iframes", () => {
  it("finds the preview frame", () => {
    expect(frames.length).toBeGreaterThan(0);
  });

  it.each(frames)("%s: is sandboxed with nothing allowed", (_file, tag) => {
    expect(tag).toMatch(/\bsandbox=""/);
    expect(tag).not.toMatch(/allow-same-origin|allow-scripts/);
    expect(tag).toMatch(/referrerPolicy="no-referrer"/);
  });
});
