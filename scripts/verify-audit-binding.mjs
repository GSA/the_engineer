#!/usr/bin/env node
// Drives one fresh Pi SDK client process through the Librarian binding in
// AGENT_DIR/mcp.json: status, search, exact get and a failing get. Prints only
// tool names, error flags, character counts and SHA-256 of what Pi received,
// so the output can be compared with the Librarian audit log without bodies.
// With an optional AUDIT_LOG it also requires four NEW records appended by this run
// (label, tool, outcome and returned SHA-256 matching) - the activation/reload check.
// usage: node verify-audit-binding.mjs PI_EXECUTABLE AGENT_DIR QUERY [AUDIT_LOG [LABEL [SERVER_NAME]]]
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { existsSync, readFileSync } from "node:fs";
import { compareAudit, resolveLibrarianToolPrefix } from "./audit-compare.mjs";
import { resolve } from "node:path";
import { pollUntil, withPiSession } from "./pi-headless.mjs";

if (process.argv.length < 5 || process.argv.length > 8) {
  throw new Error("usage: verify-audit-binding.mjs PI_EXECUTABLE AGENT_DIR QUERY [AUDIT_LOG [LABEL [SERVER_NAME]]]");
}
const auditLog = process.argv[5];
const label = process.argv[6] ?? "pi-forge";
const serverName = process.argv[7] ?? process.env.LIBRARIAN_MCP_SERVER;
const [piExecutable, agentDir, query] = [resolve(process.argv[2]), resolve(process.argv[3]), process.argv[4]];

const auditLines = () => (auditLog && existsSync(auditLog) ? readFileSync(auditLog, "utf8").split("\n").filter(Boolean) : []);
const before = auditLines();
const calls = await withPiSession(piExecutable, agentDir, async (session) => {
  const toolPrefix = await pollUntil(
    () => resolveLibrarianToolPrefix(session.getAllTools().map((t) => t.name), serverName),
    Boolean, { intervalMs: 100 });
  assert.ok(toolPrefix, "Librarian MCP tools did not become callable in Pi");
  async function call(name, args) {
    const result = await session.getToolDefinition(`${toolPrefix}${name}`)
      .execute(`audit-${name}`, args, AbortSignal.timeout(30_000));
    const complete = result.structuredContent;
    const text = complete.content.filter((block) => block.type === "text").map((b) => b.text).join("\n");
    return { tool: name, error: Boolean(complete.isError), chars: text.length,
      sha256: createHash("sha256").update(text).digest("hex"), text };
  }
  const results = [await call("status", {}), await call("search", { query })];
  const locator = JSON.parse(results[1].text).hits?.[0]?.locator;
  assert.ok(locator, "search returned no locator");
  results.push(await call("get", { locator }));
  results.push(await call("get", { locator: "documents/does-not-exist.md" }));
  return results;
});
if (auditLog) {
  const added = compareAudit(before, auditLines(), calls, label);
  console.error(`${added} new audit records match client-received payload hashes`);
}
console.log(JSON.stringify(calls.map(({ text, ...summary }) => summary), null, 2));
