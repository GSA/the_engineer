#!/usr/bin/env node
// Starts one fresh Pi SDK client on AGENT_DIR/mcp.json and lists the Kata and
// Forge MCP tools it can actually call (callable, not merely registered), so an HTTP answer from Forge is never
// mistaken for tool discovery. Makes no model request and calls no tool.
// usage: node verify-forge-tools.mjs PI_EXECUTABLE AGENT_DIR
// Prints JSON: {"tools": [...], "missing": [...]}; exits 1 when a required tool is missing.
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { pollUntil, withPiSession } from "./pi-headless.mjs";

export const REQUIRED_TOOLS = [
  "mcp__kenn_forge__kenn_forge_add_workspace_target",
  "mcp__kenn_forge__kenn_forge_add_workspace_kata_target",
  "mcp__kenn_forge__kenn_forge_list_workspace_targets",
  "mcp__kenn_forge__kenn_forge_remove_workspace_target",
];
export const REQUIRED_PREFIXES = ["mcp__kata__"];

export function missingTools(names) {
  return [
    ...REQUIRED_TOOLS.filter((name) => !names.includes(name)),
    ...REQUIRED_PREFIXES.filter((prefix) => !names.some((name) => name.startsWith(prefix))).map((p) => `${p}*`),
  ];
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? "").href) {
  if (process.argv.length !== 4) throw new Error("usage: verify-forge-tools.mjs PI_EXECUTABLE AGENT_DIR");
  const [piExecutable, agentDir] = [resolve(process.argv[2]), resolve(process.argv[3])];
  // getAllTools() also lists hidden and withdrawn definitions; only callable names count.
  const names = await withPiSession(piExecutable, agentDir, (session) => pollUntil(
    () => session.getCallableToolNames().filter((name) => name.startsWith("mcp__")),
    (found) => !missingTools(found).length,
  ));
  const missing = missingTools(names);
  console.log(JSON.stringify({ tools: names.filter((n) => /^mcp__(kata|kenn_forge)__/.test(n)).sort(), missing }, null, 2));
  process.exit(missing.length ? 1 : 0);
}
