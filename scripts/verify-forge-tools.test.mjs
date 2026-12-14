import { expect, test } from "bun:test";
import { REQUIRED_TOOLS, missingTools } from "./verify-forge-tools.mjs";

const kata = "mcp__kata__kata_show";

test("every required Forge target tool and a Kata tool must be callable", () => {
  expect(missingTools([...REQUIRED_TOOLS, kata])).toEqual([]);
});

test("a profile with only a Librarian binding reports every Kata and Forge tool missing", () => {
  expect(missingTools(["mcp__example_librarian__status"])).toEqual([...REQUIRED_TOOLS, "mcp__kata__*"]);
});

test("a missing list tool is named so the read-back cannot be skipped silently", () => {
  const names = [...REQUIRED_TOOLS.filter((name) => !name.endsWith("list_workspace_targets")), kata];
  expect(missingTools(names)).toEqual(["mcp__kenn_forge__kenn_forge_list_workspace_targets"]);
});
