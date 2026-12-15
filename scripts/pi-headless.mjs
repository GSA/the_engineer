// Shared headless Pi SDK session for the verify-*.mjs scripts. Starts one fresh
// offline client on AGENT_DIR/mcp.json (no model key, no context files, skills or
// prompt templates), runs a callback, and always shuts the session down.
import { dirname, join } from "node:path";
import { pathToFileURL } from "node:url";

export async function withPiSession(piExecutable, agentDir, run) {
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
  try {
    await session.bindExtensions({});
    return await run(session);
  } finally {
    await session.extensionRunner.emit({ type: "session_shutdown", reason: "exit" });
    session.dispose();
  }
}

// MCP servers connect in the background: re-read until done(value) or the deadline,
// then return the last value so the caller decides what a miss means.
export async function pollUntil(read, done, { timeoutMs = 30_000, intervalMs = 200 } = {}) {
  const deadline = Date.now() + timeoutMs;
  let value;
  do {
    value = read();
    if (done(value)) break;
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  } while (Date.now() < deadline);
  return value;
}
