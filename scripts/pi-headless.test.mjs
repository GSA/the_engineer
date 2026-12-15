import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { pollUntil, withPiSession } from "./pi-headless.mjs";

// A synthetic Pi SDK: index.js beside the executable records what the harness does.
function fakePi() {
  const root = mkdtempSync(join(tmpdir(), "pi-headless-"));
  const agentDir = join(root, "agent");
  mkdirSync(agentDir);
  writeFileSync(join(root, "pi"), "");
  writeFileSync(join(root, "index.js"), `
    export const events = [];
    const ext = (name) => () => name;
    export const createCodemodeExtension = ext("codemode");
    export const createToolSearchExtension = ext("tool-search");
    export const createMcpExtension = ext("mcp");
    export const SessionManager = { inMemory: () => "memory" };
    export class DefaultResourceLoader {
      constructor(options) { events.push(["loader", options]); }
      async reload() { events.push(["reload"]); }
    }
    export async function createAgentSession(options) {
      events.push(["session", options]);
      return { session: {
        bindExtensions: async () => events.push(["bind"]),
        extensionRunner: { emit: async (e) => events.push(["emit", e.type, e.reason]) },
        dispose: () => events.push(["dispose"]),
      } };
    }
  `);
  return { piExecutable: join(root, "pi"), agentDir, sdk: join(root, "index.js") };
}

test("runs the callback on a bound offline session without a model key", async () => {
  const { piExecutable, agentDir, sdk } = fakePi();
  process.env.USAI_API_KEY = "synthetic-key";
  const result = await withPiSession(piExecutable, agentDir, async () => "done");
  assert.equal(result, "done");
  assert.equal(process.env.PI_OFFLINE, "1");
  assert.equal(process.env.PI_CODING_AGENT_DIR, agentDir);
  assert.equal(process.env.USAI_API_KEY, undefined);
  const { events } = await import(sdk);
  const loader = events.find((e) => e[0] === "loader")[1];
  assert.equal(loader.cwd, agentDir);
  assert.equal(loader.noContextFiles, true);
  assert.deepEqual(loader.extensionFactories, ["codemode", "tool-search", "mcp"]);
  assert.deepEqual(events.map((e) => e[0]), ["loader", "reload", "session", "bind", "emit", "dispose"]);
});

test("shuts the session down when the callback throws", async () => {
  const { piExecutable, agentDir, sdk } = fakePi();
  await assert.rejects(withPiSession(piExecutable, agentDir, async () => { throw new Error("boom"); }), /boom/);
  const { events } = await import(sdk);
  assert.deepEqual(events.slice(-2).map((e) => e[0]), ["emit", "dispose"]);
});

test("pollUntil returns the first read that satisfies done", async () => {
  let n = 0;
  assert.equal(await pollUntil(() => ++n, (v) => v === 3, { intervalMs: 1 }), 3);
});

test("pollUntil returns the last read when the deadline passes", async () => {
  let n = 0;
  assert.ok((await pollUntil(() => ++n, () => false, { timeoutMs: 20, intervalMs: 5 })) > 1);
});
