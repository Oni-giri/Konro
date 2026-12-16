// @vitest-environment jsdom
import { afterEach, expect, it } from "vitest";
import { BUILD_META as WRITTEN_META } from "../../scripts/buildinfo.mjs";
import { BUILD_META, loadedBuildId, resetBuildState } from "./build";

afterEach(() => {
  document.head.replaceChildren();
  resetBuildState(null);
});

// The server checks the same name (BUILD_META_NAME in src/act_ci/spa.py, tests/test_web_names.py).
it("reads the build ID from the meta tag postbuild.mjs writes into index.html", () => {
  expect(BUILD_META).toBe(WRITTEN_META);
  const meta = document.createElement("meta");
  meta.setAttribute("name", WRITTEN_META);
  meta.setAttribute("content", "0123abcd");
  document.head.append(meta);
  resetBuildState(undefined);
  expect(loadedBuildId()).toBe("0123abcd");
});
