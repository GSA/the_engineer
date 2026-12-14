#!/usr/bin/env node
// Starts one fresh Pi SDK client on AGENT_DIR/mcp.json and lists the Kata and
// Forge MCP tools it can actually call (callable, not merely registered), so an HTTP answer from Forge is never
// mistaken for tool discovery. Makes no model request and calls no tool.
// usage: node verify-forge-tools.mjs PI_EXECUTABLE AGENT_DIR
// Prints JSON: {"tools": [...], "missing": [...]}; exits 1 when a required tool is missing.
import { dirname, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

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
  process.env.PI_OFFLINE = "1";
  process.env.PI_CODING_AGENT_DIR = agentDir;
  delete process.env.USAI_API_KEY;
  const { createAgentSession, createCodemodeExtension, createMcpExtension, createToolSearchExtension,
    DefaultResourceLoader, SessionManager } = await import(pathToFileURL(join(dirname(piExecutable), "index.js")).href);
  const resourceLoader = new DefaultResourceLoader({
    cwd: agentDir, agentDir, noContextFiles: true, noSkills: true, noPromptTemplates: true,
    extensionFactories: [createCodemodeExtension(), createToolSearchExtension(), createMcpExtension()],
  });
  await resourceLoader.reload();
  const { session } = await createAgentSession({
    cwd: agentDir, agentDir, resourceLoader, sessionManager: SessionManager.inMemory(),
  });
  let names = [];
  try {
    await session.bindExtensions({});
    // MCP servers connect in the background; poll until every required tool is callable.
    const deadline = Date.now() + 30_000;
    do {
      // getAllTools() also lists hidden and withdrawn definitions; only callable names count.
      names = session.getCallableToolNames().filter((name) => name.startsWith("mcp__"));
      if (!missingTools(names).length) break;
      await new Promise((resolve) => setTimeout(resolve, 200));
    } while (Date.now() < deadline);
  } finally {
    await session.extensionRunner.emit({ type: "session_shutdown", reason: "exit" });
    session.dispose();
  }
  const missing = missingTools(names);
  console.log(JSON.stringify({ tools: names.filter((n) => /^mcp__(kata|kenn_forge)__/.test(n)).sort(), missing }, null, 2));
  process.exit(missing.length ? 1 : 0);
}
