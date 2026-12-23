import { afterEach, beforeEach, expect, test } from "bun:test";
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import forgeWorkspaceExtension, { humanOnlyPublication } from "./index.ts";
import { forgeApiBaseUrl, ownForgeTargetKey, ownForgeTargetKeys } from "./forge-api.ts";
import { REVIEW_LOOP_PROMPT } from "./roborev-budget.ts";
import { FINISHING_BRANCH_OVERRIDE, FORGE_WORKSPACE_SECTION } from "./prompts.ts";

let server;
let cwd;
let hookKeys;
let runtimeSessions;
let reportedSessions;
let hooks;
let confirms;
let contextRequests;
let summaryRequests;
let summaryAuth;
let summaryResponse;
let workspaceTargets;
const saved = { ...process.env };
const savedArgv = [...process.argv];

beforeEach(() => {
    hookKeys = [];
    runtimeSessions = [];
    reportedSessions = [];
    hooks = [];
    confirms = [];
    contextRequests = [];
    summaryRequests = [];
    summaryAuth = [];
    summaryResponse = { status: 200, text: "" };
    workspaceTargets = { status: 200, body: { targets: [], kata_available: true } };
    cwd = mkdtempSync(join(tmpdir(), "forge-ext-"));
    writeFileSync(join(cwd, "AGENTS.override.md"), "- Workspace ID: `ws1`\n");
    execFileSync("git", ["init", "-q", "-b", "feature-a", cwd]);
    server = Bun.serve({
        port: 0,
        async fetch(req) {
            const path = new URL(req.url).pathname;
            if (path === "/chat/completions") {
                summaryAuth.push(req.headers.get("Authorization"));
                summaryRequests.push(await req.json());
                return Response.json(
                    { choices: [{ message: { content: summaryResponse.text } }], usage: { prompt_tokens: 120, completion_tokens: 30 } },
                    { status: summaryResponse.status },
                );
            }
            if (path.endsWith("/workspaces/ws1/targets")) {
                workspaceTargets.reads = (workspaceTargets.reads ?? 0) + 1;
                const next = workspaceTargets.sequence?.length ? workspaceTargets.sequence.shift() : workspaceTargets.body;
                return Response.json(next, { status: workspaceTargets.status });
            }
            if (path.endsWith("/workspaces/ws1/runtime")) {
                return Response.json({ sessions: runtimeSessions });
            }
            if (path.endsWith("/workspaces/ws1/agent-sessions")) {
                return Response.json({ sessions: reportedSessions });
            }
            if (path.endsWith("/agent-hooks/claude")) {
                const body = await req.json();
                contextRequests.push({ key: req.headers.get("X-Kenn-Forge-Runtime-Session-Key"), body });
                return Response.json({ hook_output: { hookSpecificOutput: { additionalContext: "ctx" } } });
            }
            if (path.endsWith("/agent-hooks/pi")) {
                const body = await req.json();
                hookKeys.push(req.headers.get("X-Kenn-Forge-Runtime-Session-Key"));
                hooks.push(body);
                return Response.json({});
            }
            return new Response("not found", { status: 404 });
        },
    });

    process.env.ENGINEER_FORGE_READBACK_DELAY_MS = "0";
    delete process.env.KENN_FORGE_RUNTIME_SESSION_KEY;
    delete process.env.PI_SUBAGENT_EXTENSION_BINDINGS;
    delete process.env.PI_SUBAGENT_CHILD;
    delete process.env.PI_SUBAGENT_RUNNER_PID;
    process.env.KENN_FORGE_API_URL = `http://127.0.0.1:${server.port}`;
    process.env.AGENTSVIEW_DIRECT_API_DIR = join(cwd, "direct-api");
});

const usaiRegistry = (key = "synthetic-summary-test-key") => ({
    getApiKeyForProvider: async (provider) => (provider === "usai" ? key : undefined),
});

async function summarizePr({ shortStat, draft, summary, status = 200, command = "gh pr create --body-file draft.md",
    registry = usaiRegistry() }) {
    const url = "https://github.com/example/project/pull/42";
    // The key reaches the extension only through Pi's model registry; a decoy proves the environment is ignored.
    process.env.USAI_API_KEY = "environment-decoy-must-not-be-used";
    process.env.PI_CODING_AGENT_DIR = cwd;
    process.env.PATH = `${cwd}:${process.env.PATH}`;
    process.env.TEST_PR = JSON.stringify({ url, title: "Update widget behavior", body: draft, baseRefName: "main" });
    process.env.TEST_SHORT_STAT = shortStat;
    process.env.TEST_EDIT_PATH = join(cwd, "edited-body");
    writeFileSync(join(cwd, "models.json"), JSON.stringify({
        providers: { usai: { baseUrl: `http://127.0.0.1:${server.port}` } },
    }));
    writeFileSync(join(cwd, "gh"), `#!${process.execPath}
import { readFileSync, writeFileSync } from "node:fs";
if (process.argv[3] === "view") console.log(process.env.TEST_PR);
else if (process.argv[3] === "edit") writeFileSync(process.env.TEST_EDIT_PATH, readFileSync(0));
else process.exit(1);
`, { mode: 0o700 });
    writeFileSync(join(cwd, "git"), `#!${process.execPath}
if (process.argv.includes("--shortstat")) console.log(process.env.TEST_SHORT_STAT);
else if (process.argv.includes("--stat")) console.log(" widgets.ts | 2 +-");
else if (process.argv.includes("log")) console.log("abc123 Update widget behavior");
else process.exit(1);
`, { mode: 0o700 });
    summaryResponse = { status, text: summary };
    const h = load();
    const ctx = makeCtx({ mode: "print" });
    if (registry) ctx.modelRegistry = registry;
    await h.tool_execution_start({
        toolName: "bash", toolCallId: "pr-write", args: { command },
    }, ctx);
    await h.tool_execution_end({
        toolName: "bash", toolCallId: "pr-write", result: { content: [{ text: url }] },
    }, ctx);
    return existsSync(process.env.TEST_EDIT_PATH) ? readFileSync(process.env.TEST_EDIT_PATH, "utf8") : null;
}

for (const scenario of [
    {
        name: "tiny fix",
        shortStat: "1 file changed, 1 insertion(+), 1 deletion(-)",
        draft: "Fix the widget label typo.\n\nKata: example#abcd",
        summary: "Fix the widget label typo.\n\nKata: example#abcd",
    },
    {
        name: "large mechanical change",
        shortStat: "40 files changed, 800 insertions(+), 800 deletions(-)",
        draft: "Rename the widget import across callers; behavior is unchanged.\n\nCloses #12",
        summary: "Rename the widget import across callers; behavior is unchanged.\n\nCloses #12",
    },
    {
        name: "multi-concern change",
        shortStat: "6 files changed, 180 insertions(+), 40 deletions(-)",
        draft: "Add widget export and change its storage format. Existing stores require migration.\n\nKata: example#abcd",
        summary: "Add widget export.\n\n## Compatibility\nExisting stores require migration.\n\nKata: example#abcd",
    },
]) {
    test(`PR formatter allows content-led structure for a ${scenario.name}`, async () => {
        expect(await summarizePr(scenario)).toBe(`${scenario.summary}\n`);
        expect(summaryRequests).toHaveLength(1);
        const prompt = summaryRequests[0].messages[0].content;
        expect(prompt).toContain(scenario.draft);
        expect(prompt).toContain(scenario.shortStat);
        expect(prompt).not.toMatch(/Size tier:|followed by|(?:\d+-\d+|\d+)\s+(?:flat |structured )?bullet points/i);
        const event = { systemPromptOptions: { sections: {} } };
        await load().before_agent_start(event, makeCtx({ mode: "print" }));
        expect(event.systemPromptOptions.sections.forge_workspace).not.toMatch(/\d+-\d+ bullets/);
    });
}

// Pushing main is enforced by the git pre-push hook that `local_env.py
// init-repo` installs (scripts/repo_init.py), which sees the real destination.
// The extension only gates `gh` PR merges, which no git hook can see.
test("the extension no longer parses git push commands", () => {
    for (const command of [
        "git push origin main",
        "git push -u origin HEAD",
        "cd ../main-checkout && git push",
        "git checkout main && git push origin HEAD",
    ]) {
        expect([command, humanOnlyPublication(command)]).toEqual([command, null]);
    }
});

test("PR creation, edits and mentions of a merge are not blocked", () => {
    for (const command of [
        "gh pr create --fill",
        "gh --repo GSA/the_engineer pr create --fill",
        "gh -R GSA/the_engineer pr edit 29 --body-file /tmp/body.md",
        "gh pr view 29 && gh pr checks 29",
        "grep -n 'gh pr merge' README.md",
        "echo \"gh pr merge 29\"",
        "# gh pr merge 29\ngh pr view 29",
        "cat <<'EOF'\ngh pr merge 29\nEOF",
        "gh api repos/GSA/the_engineer/pulls/29",
    ]) {
        expect([command, humanOnlyPublication(command)]).toEqual([command, null]);
    }
});

test("merging a pull request needs human approval however gh is reached", () => {
    for (const command of [
        "gh pr merge 29 --merge",
        "timeout 120 gh pr merge 29 --merge",
        "/usr/bin/timeout 2m gh pr merge 29",
        "env -i /usr/bin/gh pr merge 29",
        "gh --repo GSA/the_engineer pr merge 29 --merge",
        "gh -R GSA/the_engineer pr merge 29",
        "gh pr --repo GSA/the_engineer merge 29",
        "gh api --method PUT /repos/GSA/the_engineer/pulls/29/merge",
        "python3 scripts/gh-local.py pr merge 29",
        "git status && python3 scripts/gh-local.py pr merge 13",
        "(cd /tmp && gh pr merge 29)",
        "echo $(gh pr merge 29)",
        "bash -c 'gh pr merge 29'",
        "bash <<'EOF'\ngh pr merge 29\nEOF",
        "cat <<EOF\n$(gh pr merge 29)\nEOF",
    ]) {
        expect([command, humanOnlyPublication(command)]).toEqual([command, "pr_merge"]);
    }
});

test("PR summary call records a Direct API session", async () => {
    const usageDir = mkdtempSync(join(tmpdir(), "direct-api-"));
    process.env.AGENTSVIEW_DIRECT_API_DIR = usageDir;
    const draft = "Secret draft body text.";
    try {
        await summarizePr({ shortStat: "1 file changed", draft, summary: "Summary." });
        const files = readdirSync(usageDir);
        expect(files).toHaveLength(1);
        const raw = readFileSync(join(usageDir, files[0]), "utf8");
        const lines = raw.trim().split("\n").map((line) => JSON.parse(line));
        expect(lines.map((line) => line.type)).toEqual(["session", "session_info", "message"]);
        expect(lines[1].name).toBe("forge PR description");
        expect(lines[2].parentId).toBe(lines[1].id);
        expect(lines[2].message).toMatchObject({
            role: "assistant",
            provider: "usai",
            model: "gemini-4-argon",
            usage: { input: 120, output: 30, cacheRead: 0, cacheWrite: 0, totalTokens: 150 },
        });
        expect(raw).not.toContain(draft);
        expect(raw).not.toContain("Summary.");
    } finally {
        rmSync(usageDir, { recursive: true, force: true });
    }
});

test("PR summary authenticates with the registry key and ignores the environment", async () => {
    const base = { shortStat: "1 file changed", draft: "Draft.", summary: "Summary." };
    expect(await summarizePr(base)).toBe("Summary.\n");
    expect(summaryAuth).toEqual(["Bearer synthetic-summary-test-key"]);
});

test("PR summary is skipped without a registry key even if the environment has one", async () => {
    for (const registry of [{ getApiKeyForProvider: async () => undefined },
        { getApiKeyForProvider: async () => { throw new Error("helper failed"); } }, null]) {
        summaryRequests.length = 0;
        const base = { shortStat: "1 file changed", draft: "Draft.", summary: "Summary.", registry };
        expect(await summarizePr(base)).toBe(null);
        expect(summaryRequests).toHaveLength(0);
    }
});

test("PR summary still applies when the usage directory is unwritable", async () => {
    const blocker = join(cwd, "not-a-dir");
    writeFileSync(blocker, "");
    process.env.AGENTSVIEW_DIRECT_API_DIR = blocker;
    expect(await summarizePr({ shortStat: "1 file changed", draft: "Draft.", summary: "Summary." })).toBe("Summary.\n");
});

test("PR formatter leaves the existing description alone when the model route fails", async () => {
    expect(await summarizePr({
        shortStat: "1 file changed, 1 insertion(+)",
        draft: "Keep this description.",
        summary: "",
        status: 503,
    })).toBeNull();
    expect(summaryRequests).toHaveLength(1);
});

test("PR formatter runs on a flagged or wrapped PR write and not on a mere mention", async () => {
    const base = { shortStat: "1 file changed, 1 insertion(+)", draft: "Keep this.", summary: "Rewritten." };
    for (const command of [
        "gh --repo GSA/the_engineer pr create --fill",
        "timeout 60 gh pr edit 29 --body-file /tmp/body.md",
        "python3 scripts/gh-local.py pr create --fill",
    ]) {
        summaryRequests.length = 0;
        rmSync(join(cwd, "edited-body"), { force: true });
        expect([command, await summarizePr({ ...base, command })]).toEqual([command, "Rewritten.\n"]);
    }
    for (const command of ['echo "gh pr create"', "grep -n 'gh pr edit' README.md"]) {
        summaryRequests.length = 0;
        rmSync(join(cwd, "edited-body"), { force: true });
        expect([command, await summarizePr({ ...base, command })]).toEqual([command, null]);
        expect([command, summaryRequests.length]).toEqual([command, 0]);
    }
});

afterEach(() => {
    server.stop(true);
    rmSync(cwd, { recursive: true, force: true });
    process.env = { ...saved };
    process.argv = [...savedArgv];
});

function makeCtx({ saved = true, mode = "tui", id = "sess-1", confirm } = {}) {
    const file = join(cwd, `${id}.jsonl`);
    if (saved) writeFileSync(file, "{}\n");
    return {
        cwd,
        mode,
        sessionManager: { getSessionId: () => id, getSessionFile: () => file },
        ...(confirm ? { hasUI: true, ui: { confirm: async (...args) => { confirms.push(args); return confirm(); } } } : {}),
    };
}

function load(tools) {
    const handlers = {};
    forgeWorkspaceExtension({
        on: (name, fn) => { handlers[name] = fn; },
        ...(tools ? { getAllTools: () => tools.map((name) => ({ name })) } : {}),
    });
    return handlers;
}

test("loaded workspace policy keeps the review allowance across resume and skill transitions", async () => {
    const h = load();
    const ctx = makeCtx();
    await h.session_start({ reason: "resume" }, ctx);
    const event = { systemPromptOptions: { sections: {} } };
    await h.before_agent_start(event, ctx);
    const policy = event.systemPromptOptions.sections.forge_workspace;
    expect(policy).toContain("coder contract's bounded roborev delivery policy and dispositions");
    expect(policy).toContain("open or update a draft PR");
    expect(policy).toContain("Reloads, resumes, and skill transitions reuse");
    for (const skill of ["writing-plans", "finishing-a-development-branch"]) {
        const result = await h.tool_result({
            toolName: "read",
            input: { path: `/skills/${skill}/SKILL.md` },
            content: [{ type: "text", text: "Original skill content" }],
        }, ctx);
        expect(result.content[0].text).toBe("Original skill content");
        const override = result.content[1].text;
        expect(override).toContain("bounded roborev delivery policy");
        expect(override).toContain("without restarting the allowance");
        expect(override).not.toContain("roborev review --branch");
    }
});

const names = () => hooks.map((h) => h.hook_event_name);

async function fireToolStart() {
    await load().tool_execution_start({ toolName: "read" }, makeCtx());
    await Bun.sleep(50);
}

test("fresh session without env key or activity reports resolves the key from the live runtime", async () => {
    runtimeSessions = [
        { key: "sh", target_key: "shell", kind: "shell", status: "running" },
        { key: "pi-live", target_key: "pi-sonnet", kind: "agent", status: "running" },
    ];
    await fireToolStart();
    expect(hookKeys).toEqual(["pi-live"]);
});

test("ambiguous live pi sessions are not guessed", async () => {
    runtimeSessions = [
        { key: "a", target_key: "pi-sonnet", kind: "agent", status: "running" },
        { key: "b", target_key: "pi-sonnet", kind: "agent", status: "running" },
    ];
    await fireToolStart();
    expect(hookKeys).toEqual([]);
});

const siblings = [
    { key: "pi-key", target_key: "pi-sonnet", kind: "agent", status: "running" },
    { key: "argon-key", target_key: "pi-argon", kind: "agent", status: "running" },
];

test("pi-argon alongside pi resolves its own key", async () => {
    process.argv = [...savedArgv.slice(0, 2), "--model", "gemini-4-argon"];
    runtimeSessions = siblings;
    await fireToolStart();
    expect(hookKeys).toEqual(["argon-key"]);
});

test("pi-argon alone resolves its key and pi alongside argon keeps its own", async () => {
    process.argv = [...savedArgv.slice(0, 2), "--model=gemini-4-argon"];
    runtimeSessions = [siblings[1]];
    await fireToolStart();
    expect(hookKeys).toEqual(["argon-key"]);

    hookKeys = [];
    process.argv = [...savedArgv.slice(0, 2)];
    runtimeSessions = siblings;
    await fireToolStart();
    expect(hookKeys).toEqual(["pi-key"]);
});

test("a session launched under the legacy pi target still resolves its key", async () => {
    runtimeSessions = [{ key: "legacy", target_key: "pi", kind: "agent", status: "running" }];
    await fireToolStart();
    expect(hookKeys).toEqual(["legacy"]);
});

test("the pi-sonnet key wins over a legacy pi key", async () => {
    runtimeSessions = [
        { key: "legacy", target_key: "pi", kind: "agent", status: "running" },
        { key: "sonnet", target_key: "pi-sonnet", kind: "agent", status: "running" },
    ];
    await fireToolStart();
    expect(hookKeys).toEqual(["sonnet"]);
});

test("pi-argon never adopts the legacy pi key", async () => {
    process.argv = [...savedArgv.slice(0, 2), "--model", "gemini-4-argon"];
    runtimeSessions = [{ key: "legacy", target_key: "pi", kind: "agent", status: "running" }];
    await fireToolStart();
    expect(hookKeys).toEqual([]);
});

test("ownForgeTargetKey prefers the launcher environment, then the model, defaulting to pi-sonnet", () => {
    const savedKey = process.env.KENN_FORGE_TARGET_KEY;
    try {
        delete process.env.KENN_FORGE_TARGET_KEY;
        process.argv = [...savedArgv.slice(0, 2)];
        expect(ownForgeTargetKey()).toBe("pi-sonnet");
        expect(ownForgeTargetKeys()).toEqual(["pi-sonnet", "pi"]);
        process.argv = [...savedArgv.slice(0, 2), "--model", "claude-opus-5"];
        expect(ownForgeTargetKey()).toBe("pi-sonnet");
        process.argv = [...savedArgv.slice(0, 2), "--model=gemini-4-argon"];
        expect(ownForgeTargetKey()).toBe("pi-argon");
        expect(ownForgeTargetKeys()).toEqual(["pi-argon"]);
        process.env.KENN_FORGE_TARGET_KEY = "pi";
        expect(ownForgeTargetKey()).toBe("pi");
        expect(ownForgeTargetKeys()).toEqual(["pi"]);
    } finally {
        if (savedKey === undefined) delete process.env.KENN_FORGE_TARGET_KEY;
        else process.env.KENN_FORGE_TARGET_KEY = savedKey;
    }
});

test("the review-loop prompt stops reviews but still publishes the branch", () => {
    expect(REVIEW_LOOP_PROMPT).toContain("Do not run further reviews or fix passes");
    expect(REVIEW_LOOP_PROMPT).toContain("never leave completed work only on a local branch");
    expect(REVIEW_LOOP_PROMPT).toContain("git push -u origin HEAD");
    expect(REVIEW_LOOP_PROMPT).toContain("gh pr create");
    expect(REVIEW_LOOP_PROMPT).toContain("gh pr edit");
    expect(REVIEW_LOOP_PROMPT).toContain("gh pr create --draft");
    expect(REVIEW_LOOP_PROMPT).toContain("roborev respond");
    expect(FINISHING_BRANCH_OVERRIDE).toContain("gh pr create --draft");
    expect(FORGE_WORKSPACE_SECTION).toContain("never blocks pushing the feature branch");
});

test("reports to the pi hook endpoint so Forge resumes with pi --session", async () => {
    process.env.KENN_FORGE_RUNTIME_SESSION_KEY = "rk";
    const h = load();
    const ctx = makeCtx();
    await h.session_start({ reason: "startup" }, ctx);
    await h.agent_settled({ aborted: false }, ctx);
    await h.session_shutdown({ reason: "quit" }, ctx);
    expect(hooks.every((x) => x.session_id === "sess-1" && x.cwd === cwd)).toBe(true);
    expect(hookKeys.every((k) => k === "rk")).toBe(true);
    // Workspace context comes from the claude endpoint without a runtime key,
    // so it records no activity or conversation.
    expect(contextRequests.map((r) => r.key)).toEqual([null]);
});

test("startup opening a saved session reports a resume", async () => {
    process.env.KENN_FORGE_RUNTIME_SESSION_KEY = "rk";
    const h = load();
    await h.session_start({ reason: "startup" }, makeCtx());
    await h.session_shutdown({ reason: "quit" }, makeCtx());
    expect(hooks).toMatchObject([{ hook_event_name: "SessionStart", source: "resume" }]);
});

test("fresh session holds events until Pi saves the session file", async () => {
    process.env.KENN_FORGE_RUNTIME_SESSION_KEY = "rk";
    const h = load();
    const ctx = makeCtx({ saved: false });
    await h.session_start({ reason: "startup" }, ctx);
    await h.before_agent_start({ prompt: "hi" }, ctx);
    await Bun.sleep(30);
    expect(hooks).toEqual([]);
    writeFileSync(ctx.sessionManager.getSessionFile(), "{}\n");
    await h.context({}, ctx);
    await h.tool_execution_start({ toolName: "read" }, ctx);
    await h.tool_execution_end({ toolName: "read" }, ctx);
    await h.agent_settled({ aborted: false }, ctx);
    await h.session_shutdown({ reason: "quit" }, ctx);
    expect(hooks[0]).toMatchObject({ hook_event_name: "SessionStart", source: "startup" });
    expect(names()).toEqual(["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"]);
});

test("quit and reload keep the session resumable; replacement ends it with a reason", async () => {
    process.env.KENN_FORGE_RUNTIME_SESSION_KEY = "rk";
    for (const reason of ["quit", "reload"]) {
        await load().session_shutdown({ reason }, makeCtx());
    }
    expect(names()).toEqual([]);
    const expected = { new: "clear", resume: "resume", fork: "clear" };
    for (const reason of Object.keys(expected)) {
        hooks = [];
        await load().session_shutdown({ reason }, makeCtx());
        expect(hooks).toMatchObject([{ hook_event_name: "SessionEnd", reason: expected[reason] }]);
    }
});

test("session start maps fork and new sources", async () => {
    process.env.KENN_FORGE_RUNTIME_SESSION_KEY = "rk";
    await load().session_start({ reason: "fork" }, makeCtx({ id: "f" }));
    const fresh = makeCtx({ saved: false, id: "n" });
    const h = load();
    await h.session_start({ reason: "new" }, fresh);
    writeFileSync(fresh.sessionManager.getSessionFile(), "{}\n");
    await h.session_shutdown({ reason: "quit" }, fresh);
    expect(hooks.map((x) => x.source)).toEqual(["fork", "clear"]);
});

test("ui prompts during a turn report input; idle prompts are not a handoff", async () => {
    process.env.KENN_FORGE_RUNTIME_SESSION_KEY = "rk";
    const h = load();
    const ctx = makeCtx();
    await h.ui_prompt_start({ kind: "select" }, ctx);
    await h.ui_prompt_end({ kind: "select" }, ctx);
    await h.before_agent_start({ prompt: "x" }, ctx);
    await h.ui_prompt_start({ kind: "confirm" }, ctx);
    await h.ui_prompt_end({ kind: "confirm" }, ctx);
    await h.agent_settled({ aborted: true }, ctx);
    await h.session_shutdown({ reason: "quit" }, ctx);
    expect(names()).toEqual(["UserPromptSubmit", "Notification", "PostToolUse", "Stop"]);
    expect(hooks[1].notification_type).toBe("elicitation_dialog");
});

test("non-interactive pi processes report nothing", async () => {
    process.env.KENN_FORGE_RUNTIME_SESSION_KEY = "rk";
    const h = load();
    const ctx = makeCtx({ mode: "print" });
    await h.session_start({ reason: "startup" }, ctx);
    await h.agent_settled({ aborted: false }, ctx);
    await h.session_shutdown({ reason: "new" }, ctx);
    expect(hooks).toEqual([]);
});

test("a termination signal ends the session as other so Forge resumes it", async () => {
    process.env.KENN_FORGE_RUNTIME_SESSION_KEY = "rk";
    const piSignalHandler = () => {};
    process.prependListener("SIGHUP", piSignalHandler);
    try {
        const before = process.listenerCount("SIGHUP");
        const h = load();
        const ctx = makeCtx();
        await h.session_start({ reason: "startup" }, ctx);
        process.emit("SIGHUP", "SIGHUP");
        await h.session_shutdown({ reason: "quit" }, ctx);
        expect(hooks.at(-1)).toMatchObject({ hook_event_name: "SessionEnd", reason: "other" });
        expect(process.listenerCount("SIGHUP")).toBe(before);
    } finally {
        process.off("SIGHUP", piSignalHandler);
    }
});

test("background subagent runner processes stay isolated from Forge hooks, sections, and Superpowers bootstrap", async () => {
    process.env.KENN_FORGE_RUNTIME_SESSION_KEY = "rk";
    process.env.PI_SUBAGENT_CHILD = "1";
    process.env.PI_SUBAGENT_RUNNER_PID = "99999";
    const h = load();
    const ctx = makeCtx();
    await h.session_start({ reason: "startup" }, ctx);
    const beforeEvent = { systemPromptOptions: { sections: {} } };
    await h.before_agent_start(beforeEvent, ctx);
    expect(beforeEvent.systemPromptOptions.sections.forge_workspace).toBeUndefined();
    expect(contextRequests).toEqual([]);
    expect(hooks).toEqual([]);

    const contextResult = await h.context({
        messages: [
            {
                role: "user",
                content: [{ type: "text", text: "<EXTREMELY_IMPORTANT>\nsuperpowers:using-superpowers bootstrap for pi\n</EXTREMELY_IMPORTANT>" }],
            },
            {
                role: "user",
                content: [{ type: "text", text: "Subagent task prompt" }],
            },
        ],
    }, ctx);
    expect(contextResult?.messages).toHaveLength(1);
    expect(contextResult?.messages[0].content[0].text).toBe("Subagent task prompt");

    const skillResult = await h.tool_result({
        toolName: "read",
        input: { path: "/skills/writing-plans/SKILL.md" },
        content: [{ type: "text", text: "Original skill content" }],
    }, ctx);
    expect(skillResult).toBeUndefined();
});

test("skill overrides follow the skill's frontmatter name, not the path suffix", async () => {
    process.env.KENN_FORGE_RUNTIME_SESSION_KEY = "rk";
    const h = load();
    const ctx = makeCtx();
    await h.session_start({ reason: "startup" }, ctx);
    const read = (path, text) =>
        h.tool_result({ toolName: "read", input: { path }, content: [{ type: "text", text }] }, ctx);
    const named = await read("/anywhere/else/SKILL.md", "---\nname: writing-plans\ndescription: x\n---\nbody");
    expect(named.content[1].text).toContain("bounded roborev delivery policy");
    expect(await read("/skills/not-writing-plans/SKILL.md", "---\nname: other\n---\nbody")).toBeUndefined();
    expect(await read("/skills/writing-plans/NOTES.md", "body")).toBeUndefined();
});

// Bounded roborev review loops: the first branch review is allowed, later
// full-branch reviews need the human, and findings on fix commits go to the
// owner instead of another fix pass.
const call = (h, command, ctx = makeCtx({ mode: "print" })) =>
    h.tool_call({ toolName: "bash", toolCallId: "c1", input: { command } }, ctx);
const finding = (n, severity, path, problem) =>
    `### ${n}. ${severity}\n\n**Location:** ${path}:10-12\n\n**Problem:** ${problem}\n\n**Fix:** change it.\n`;
const ORIGINAL = finding(1, "Medium", "src/widget.ts", "The widget cache never invalidates when the store format changes.");
const result = (h, command, text, ctx = makeCtx({ mode: "print" })) =>
    h.tool_result({ toolName: "bash", toolCallId: "c1", input: { command }, content: [{ type: "text", text }] }, ctx);

test("the first branch review is allowed and the second is blocked in non-interactive sessions", async () => {
    const h = load();
    expect(await call(h, "roborev review --branch --wait --min-severity medium")).toBeUndefined();
    const blocked = await call(h, "roborev review --branch --wait --min-severity medium");
    expect(blocked.block).toBe(true);
    expect(blocked.reason).toContain("review budget");
    expect(blocked.reason).toContain("loop");
    expect(blocked.reason).toContain("human");
});

test("roborev text inside a heredoc is data and spends no review budget", async () => {
    const h = load();
    const note = "Run `roborev review --branch` once.";
    for (let i = 0; i < 2; i++) {
        expect(await call(h, `gh pr comment 1 --body-file - <<'EOF'\n${note}\nEOF`)).toBeUndefined();
    }
    expect(await call(h, `git commit -F - <<'EOF'\nDrop the old roborev refine loop\n\nroborev refine\nEOF`)).toBeUndefined();
    // The real review is still the first one, and the second is still blocked.
    expect(await call(h, "roborev review --branch --wait")).toBeUndefined();
    expect((await call(h, "roborev review --branch --wait")).block).toBe(true);
});

test("a heredoc roborev mention does not turn off the rtk rewrite", async () => {
    rtkFixture();
    const command = "git commit -F - <<'EOF'\nroborev refine\nEOF";
    expect((await bashCall(load(), command)).input.command).toBe(`rtk ${command}`);
});

test("a second branch review needs the human and runs only when confirmed", async () => {
    const h = load();
    await call(h, "roborev review --branch");
    const declined = await call(h, "roborev review --branch", makeCtx({ confirm: () => false }));
    expect(declined.block).toBe(true);
    expect(confirms).toHaveLength(1);
    const allowed = await call(h, "roborev review --branch=feature-a", makeCtx({ confirm: () => true }));
    expect(allowed).toBeUndefined();
});

test("the branch review count survives reload, resume and a new session", async () => {
    await call(load(), "cd . && roborev review --branch --wait");
    const reloaded = load();
    await reloaded.session_start({ reason: "resume" }, makeCtx({ id: "sess-2" }));
    const blocked = await call(reloaded, "bash -c 'roborev review --since main'", makeCtx({ mode: "print", id: "sess-2" }));
    expect(blocked.block).toBe(true);
});

test("each branch keeps its own review budget", async () => {
    await call(load(), "roborev review --branch");
    execFileSync("git", ["-C", cwd, "symbolic-ref", "HEAD", "refs/heads/feature-b"]);
    expect(await call(load(), "roborev review --branch")).toBeUndefined();
});

test("a fix-commit review is allowed after the branch review", async () => {
    const h = load();
    await call(h, "roborev review --branch --wait");
    for (const command of ["roborev review abc123 --wait --min-severity medium", "roborev review", "roborev review --dirty"]) {
        expect(await call(h, command)).toBeUndefined();
    }
});

test("refine and unscoped fix loops need the human like a second branch review", async () => {
    const h = load();
    for (const command of ["roborev refine", "roborev fix", "roborev fix --open"]) {
        expect((await call(h, command)).block).toBe(true);
    }
    expect(await call(h, "roborev fix 42")).toBeUndefined();
    expect(await call(h, "roborev show 42")).toBeUndefined();
});

test("new findings on a fix commit are recorded for the owner and trigger the loop self-check", async () => {
    const h = load();
    await call(h, "roborev review --branch --wait");
    await result(h, "roborev review --branch --wait", ORIGINAL);
    const fix = "roborev review abc123 --wait";
    await call(h, fix);
    const out = await result(h, fix, finding(1, "High", "src/other.ts", "The exporter drops trailing rows."));
    const text = out.content.map((part) => part.text).join("\n");
    expect(text).toContain("outside the original findings");
    expect(text).toContain("roborev respond");
    expect(text).toContain("Do not action");
    expect(text).toContain("assess whether you are in a review loop");
    const event = { systemPromptOptions: { sections: {} } };
    await h.before_agent_start(event, makeCtx());
    expect(event.systemPromptOptions.sections.forge_workspace).toContain("Stop and assess whether you are in a review loop");
    // The escalation persists across a reload.
    const reloaded = { systemPromptOptions: { sections: {} } };
    await load().before_agent_start(reloaded, makeCtx());
    expect(reloaded.systemPromptOptions.sections.forge_workspace).toContain("Stop and assess whether you are in a review loop");
});

test("a recurring finding on a fix commit triggers the self-check as recurring", async () => {
    const h = load();
    await call(h, "roborev review --branch --wait");
    await result(h, "roborev review --branch --wait", ORIGINAL);
    const out = await result(h, "roborev review abc123 --wait", finding(1, "Medium", "src/widget.ts", "The widget cache never invalidates when the store format changes again."));
    const text = out.content.map((part) => part.text).join("\n");
    expect(text).toContain("recurring");
    expect(text).toContain("assess whether you are in a review loop");
});

test("a clean or low-only fix-commit review leaves the result and prompt alone", async () => {
    const h = load();
    await call(h, "roborev review --branch --wait");
    await result(h, "roborev review --branch --wait", ORIGINAL);
    expect(await result(h, "roborev review abc123 --wait", "## Summary\n\nNo issues found.")).toBeUndefined();
    expect(await result(h, "roborev review abc123 --wait", finding(1, "Low", "src/x.ts", "Rename a variable."))).toBeUndefined();
    const event = { systemPromptOptions: { sections: {} } };
    await h.before_agent_start(event, makeCtx());
    expect(event.systemPromptOptions.sections.forge_workspace).not.toContain("Stop and assess whether you are in a review loop");
});

test("originals are read from roborev show when the branch review ran in the background", async () => {
    const h = load();
    await call(h, "roborev review --branch");
    await result(h, "roborev show 7", ORIGINAL);
    const out = await result(h, "roborev review abc123 --wait", finding(1, "Medium", "src/widget.ts", "The widget cache never invalidates when the store format changes."));
    expect(out.content.map((part) => part.text).join("\n")).toContain("recurring");
});

test("a blocked second branch review also arms the self-check prompt", async () => {
    const h = load();
    await call(h, "roborev review --branch");
    await call(h, "roborev review --branch");
    const event = { systemPromptOptions: { sections: {} } };
    await h.before_agent_start(event, makeCtx());
    expect(event.systemPromptOptions.sections.forge_workspace).toContain("Stop and assess whether you are in a review loop");
});

test("workspace policy states the enforced review budget and original-finding scope", async () => {
    const event = { systemPromptOptions: { sections: {} } };
    await load().before_agent_start(event, makeCtx());
    const policy = event.systemPromptOptions.sections.forge_workspace;
    expect(policy).toContain("Pi enforces the review budget");
    expect(policy).toContain("only the findings recorded in the first review");
    expect(policy).toContain("`roborev review <sha>`");
});

test("a failing review that exits nonzero is still screened and recorded", async () => {
    const h = load();
    const failing = (command, text) => h.tool_result({
        toolName: "bash", toolCallId: "c1", isError: true, input: { command },
        content: [{ type: "text", text: `Enqueued job 5 for abc\n${text}\n\nCommand exited with code 1` }],
    }, makeCtx({ mode: "print" }));
    await call(h, "roborev review --branch --wait");
    await failing("roborev review --branch --wait", ORIGINAL);
    await call(h, "roborev review abc123 --wait");
    const out = await failing("roborev review abc123 --wait", finding(1, "High", "src/other.ts", "The exporter drops trailing rows."));
    expect(out.content.map((part) => part.text).join("\n")).toContain("outside the original findings");
});

test("single-argument and --sha ranges count as branch reviews", async () => {
    for (const range of ["roborev review main..HEAD", "roborev review --sha main...HEAD", "roborev review --sha=main..HEAD"]) {
        execFileSync("git", ["-C", cwd, "symbolic-ref", "HEAD", `refs/heads/b-${range.length}`]);
        const h = load();
        expect(await call(h, range)).toBeUndefined();
        expect((await call(h, range)).block).toBe(true);
    }
});

test("a fix review enqueued without --wait is screened when its job is shown", async () => {
    const h = load();
    await call(h, "roborev review --branch");
    await result(h, "roborev review --branch", "Enqueued job 10 for abc..def");
    await result(h, "roborev show 10", ORIGINAL);
    await call(h, "roborev review abc123");
    await result(h, "roborev review abc123", "Enqueued job 11 for abc123");
    const out = await result(h, "roborev show --job 11", finding(1, "High", "src/other.ts", "The exporter drops trailing rows."));
    const text = out.content.map((part) => part.text).join("\n");
    expect(text).toContain("outside the original findings");
    const event = { systemPromptOptions: { sections: {} } };
    await h.before_agent_start(event, makeCtx());
    expect(event.systemPromptOptions.sections.forge_workspace).toContain("Stop and assess whether you are in a review loop");
});

test("showing the original branch job again does not replace its recorded findings", async () => {
    const h = load();
    await call(h, "roborev review --branch");
    await result(h, "roborev review --branch", "Enqueued job 10 for abc..def");
    await result(h, "roborev show 10", ORIGINAL);
    await result(h, "roborev show 10", finding(1, "Medium", "src/else.ts", "A different problem entirely."));
    await call(h, "roborev review abc123 --wait");
    const out = await result(h, "roborev review abc123 --wait", finding(1, "Medium", "src/widget.ts", "The widget cache never invalidates when the store format changes."));
    expect(out.content.map((part) => part.text).join("\n")).toContain("recurring");
});

// Writing subagents get managed worktrees in Forge workspaces so they never
// share the workspace checkout; read-only agents and explicit choices stay put.
const launch = (h, input, ctx = makeCtx({ mode: "print" })) =>
    h.tool_call({ toolName: "subagent", toolCallId: "s1", input }, ctx).then(() => input);

test("writing subagents launch in a managed worktree by default", async () => {
    const h = load();
    expect((await launch(h, { agent: "worker", task: "t" })).worktree).toBe(true);
    expect((await launch(h, { agent: "delegate", task: "t" })).worktree).toBe(true);
    const fanout = await launch(h, {
        workflow: "parallel",
        args: { tasks: [{ agent: "scout", task: "a" }, { agent: "worker", task: "b" }] },
    });
    expect(fanout.worktree).toBe(true);
});

test("read-only, management, resume and explicit launches are left alone", async () => {
    const h = load();
    expect((await launch(h, { agent: "scout", task: "t" })).worktree).toBeUndefined();
    expect((await launch(h, { agent: "reviewer", task: "t" })).worktree).toBeUndefined();
    expect((await launch(h, {
        workflow: "parallel", args: { tasks: [{ agent: "scout", task: "a" }, { agent: "oracle", task: "b" }] },
    })).worktree).toBeUndefined();
    expect((await launch(h, { action: "resume", id: "r1", message: "m" })).worktree).toBeUndefined();
    expect((await launch(h, { action: "status", agent: "worker" })).worktree).toBeUndefined();
    expect((await launch(h, { agent: "worker", task: "t", worktree: false })).worktree).toBe(false);
    expect((await launch(h, { agent: "worker", task: "t", options: { isolation: "none" } })).worktree).toBeUndefined();
    expect((await launch(h, { agent: "worker", task: "t", options: { worktree: false } })).worktree).toBeUndefined();
});

test("subagent worktrees are placed under the Pi agent dir, outside Forge worktrees", async () => {
    delete process.env.PI_SUBAGENTS_WORKTREE_DIR;
    process.env.PI_CODING_AGENT_DIR = join(cwd, "pi-agent");
    await launch(load(), { agent: "worker", task: "t" });
    expect(process.env.PI_SUBAGENTS_WORKTREE_DIR).toBe(join(cwd, "pi-agent", "subagent-worktrees"));
    process.env.PI_SUBAGENTS_WORKTREE_DIR = "/custom";
    await launch(load(), { agent: "worker", task: "t" });
    expect(process.env.PI_SUBAGENTS_WORKTREE_DIR).toBe("/custom");
});

test("outside a Forge workspace subagent launches are unchanged", async () => {
    rmSync(join(cwd, "AGENTS.override.md"));
    const h = load();
    expect((await launch(h, { agent: "worker", task: "t" })).worktree).toBeUndefined();
});

test("workspace policy explains how to land subagent patches and clean up leftovers", async () => {
    const event = { systemPromptOptions: { sections: {} } };
    await load().before_agent_start(event, makeCtx());
    const policy = event.systemPromptOptions.sections.forge_workspace;
    expect(policy).toContain("`worker` and `delegate`");
    expect(policy).toContain("git apply --3way <patch>");
    expect(policy).toContain("Worktree handoff");
    expect(policy).toContain("git worktree remove");
});

// Recovery hints: a failed tool result gets one line saying how to recover,
// for the causes that recur in session history (context/tool-failures.md).
const failed = (h, toolName, input, text, ctx = makeCtx({ mode: "print" })) =>
    h.tool_result({ toolName, toolCallId: "f1", isError: true, input, content: [{ type: "text", text }] }, ctx);
const hintText = (out) => (out?.content ?? []).map((part) => part.text).join("\n");

test("failed kata calls outside a bound workspace say how to bind or pass --project", async () => {
    const h = load();
    const out = await failed(h, "bash", { command: "kata list --agent" },
        "ERR list not_found: no .kata.toml ancestor and no git ancestor\n\nCommand exited with code 4");
    const text = hintText(out);
    expect(text).toContain("Recovery:");
    expect(text).toContain("--project");
    expect(text).toContain("workspace worktree");
});

test("an unregistered kata project points at kata projects list", async () => {
    const h = load();
    const text = hintText(await failed(h, "bash", { command: "kata list --project nope" },
        "kata: project nope is not registered\nCommand exited with code 4"));
    expect(text).toContain("kata projects list");
});

test("kata daemon_unavailable points at the service and the health check", async () => {
    const h = load();
    const text = hintText(await failed(h, "bash", { command: "kata show abcd" },
        "ERR show daemon_unavailable: connection refused\nCommand exited with code 7"));
    expect(text).toContain("local_env.py status");
    expect(text).toContain("tool-health.py");
});

test("kata argument-count errors point at kata <command> --help", async () => {
    const h = load();
    const text = hintText(await failed(h, "bash", { command: "kata comment abcd 'long text'" },
        "kata: accepts 1 arg(s), received 2\nCommand exited with code 2"));
    expect(text).toContain("kata comment --help");
    expect(text).toContain("-m");
});

test("git identity errors say to set the repository-local identity, not global", async () => {
    const h = load();
    const text = hintText(await failed(h, "bash", { command: "git commit -m x" },
        "Author identity unknown\nfatal: empty ident name\nCommand exited with code 128"));
    expect(text).toContain("git config user.name");
    expect(text).not.toContain("--global");
});

test("a read of a missing path names the working directory", async () => {
    const h = load();
    const text = hintText(await failed(h, "read", { path: "context/project.md" },
        "ENOENT: no such file or directory, access '/w/context/project.md'"));
    expect(text).toContain(cwd);
    expect(text).toContain("ls");
});

test("a read offset past the end says to read from line 1", async () => {
    const h = load();
    const text = hintText(await failed(h, "read", { path: "a", offset: 200 },
        "Offset 200 is beyond end of file (199 lines total)"));
    expect(text).toContain("199");
});

test("edit text that does not match says to re-read and use unique context", async () => {
    const h = load();
    const text = hintText(await failed(h, "edit", { path: "a" }, "Could not find the exact text in a."));
    expect(text).toContain("Re-read");
});

test("edit with string edits says edits must be an array of objects", async () => {
    const h = load();
    const text = hintText(await failed(h, "edit", { path: "a" },
        'Validation failed for tool "edit":\n  - edits.0: must be object'));
    expect(text).toContain("array of objects");
});

test("an output-token-limit failure says to split the call", async () => {
    const h = load();
    const text = hintText(await failed(h, "bash", { command: "cat <<E" },
        'Tool call "bash" was not executed: the response hit the output token limit'));
    expect(text).toContain("smaller");
});

test("unknown failures, successes and already-hinted results are left alone", async () => {
    const h = load();
    expect(await failed(h, "web_search", {}, "weird")).toBeUndefined();
    expect(await h.tool_result({ toolName: "bash", toolCallId: "f1", input: { command: "kata list" },
        content: [{ type: "text", text: "no .kata.toml ancestor" }] }, makeCtx({ mode: "print" }))).toBeUndefined();
    const once = await failed(h, "bash", { command: "kata list" }, "no .kata.toml ancestor");
    expect(await h.tool_result({ toolName: "bash", toolCallId: "f1", isError: true, input: { command: "kata list" },
        content: once.content }, makeCtx({ mode: "print" }))).toBeUndefined();
});

// PR evidence hook: a successful `gh pr create` for a Jira-sourced or
// `evidence`-labelled Kata task gets the evidence its change type needs.
function evidenceFixture({ meta = {}, labels = [], classify = { base: "origin/main", changes: { ui: ["a.css"], api: [], backend: [], docs: [] }, evidence: ["walkthrough"] } } = {}) {
    const root = join(cwd, "runtime");
    mkdirSync(join(root, "scripts"), { recursive: true });
    writeFileSync(join(root, "scripts", "demo-capture.py"),
        `import json,sys\nassert sys.argv[1]=="classify"\nprint(json.dumps(${JSON.stringify(classify)}))\n`);
    writeFileSync(join(cwd, "kata"), `#!/bin/sh\necho '${JSON.stringify({ issue: { metadata: meta }, labels: labels.map((label) => ({ label })) })}'\n`, { mode: 0o700 });
    process.env.PATH = `${cwd}:${saved.PATH}`;
    process.env.ENGINEER_RUNTIME_ROOT = root;
    process.env.KATA_REF = "example#abcd";
}
const prCreatedRaw = (h, command = "gh pr create --fill", isError = false) => h.tool_result({
    toolName: "bash", toolCallId: "p1", isError, input: { command },
    content: [{ type: "text", text: "https://github.com/example/project/pull/42\n" }],
}, makeCtx({ mode: "print" }));
// The evidence hook's note only; the association read-back has its own tests below.
const prCreated = async (h, command, isError) => {
    const out = await prCreatedRaw(h, command, isError);
    const parts = (out?.content ?? []).filter((part) => !part.text.includes("## Forge PR association"));
    return out && parts.length > 1 ? { ...out, content: parts } : undefined;
};

test("PR creation for a Jira-sourced task names the walkthrough to capture and publish", async () => {
    evidenceFixture({ meta: { "jira.key": "SYN-7" } });
    const text = hintText(await prCreated(load()));
    expect(text).toContain("PR evidence (SYN-7)");
    expect(text).toContain("a.css");
    expect(text).toContain("capture --walkthrough");
    expect(text).toContain("--ticket SYN-7");
    expect(text).toContain("publish <bundle> --pr 42");
});

test("PR creation for an evidence-labelled backend task asks for before/after test evidence", async () => {
    evidenceFixture({ labels: ["evidence"], classify: { base: "origin/main", changes: { ui: [], api: [], backend: ["x.py"], docs: [] }, evidence: ["test-evidence"] } });
    const text = hintText(await prCreated(load()));
    expect(text).toContain("demo-capture.py evidence --task example#abcd");
    expect(text).toContain("--data FILE");
    expect(text).toContain("--before origin/main");
    expect(text).not.toContain("--walkthrough");
});

test("PR evidence hook leaves owner-requested, docs-only, failed and non-create calls alone", async () => {
    evidenceFixture();
    expect(await prCreated(load())).toBeUndefined();
    evidenceFixture({ meta: { "jira.key": "SYN-7" }, classify: { base: "origin/main", changes: { ui: [], api: [], backend: [], docs: ["a.md"] }, evidence: [] } });
    expect(await prCreated(load())).toBeUndefined();
    evidenceFixture({ meta: { "jira.key": "SYN-7" } });
    expect(await prCreated(load(), "gh pr create --fill", true)).toBeUndefined();
    expect(await prCreated(load(), "gh pr edit 42 --body x")).toBeUndefined();
    expect(await prCreated(load(), "echo gh pr create")).toBeUndefined();
    delete process.env.KATA_REF;
    expect(await prCreated(load())).toBeUndefined();
});

test("PR evidence commands use the runtime script and the PR's own base", async () => {
    evidenceFixture({ meta: { "jira.key": "SYN-7" }, classify: { base: "release", changes: { ui: ["a.css"], api: ["api/x.py"], backend: [], docs: [] }, evidence: ["walkthrough", "test-evidence"] } });
    writeFileSync(join(process.env.ENGINEER_RUNTIME_ROOT, "scripts", "demo-capture.py"),
        `import json,sys\nassert sys.argv[1:]==["classify","--base","origin/release"], sys.argv\nprint(json.dumps({"base":"origin/release","changes":{"ui":["a.css"],"api":["api/x.py"],"backend":[],"docs":[]},"evidence":["walkthrough","test-evidence"]}))\n`);
    const text = hintText(await prCreated(load(), "gh pr create --base release --fill"));
    const script = join(process.env.ENGINEER_RUNTIME_ROOT, "scripts", "demo-capture.py");
    expect(text).toContain(`python3 ${script} capture --walkthrough --base origin/release`);
    expect(text).toContain(`python3 ${script} evidence`);
    expect(text).toContain("--before origin/release");
    expect(text).toContain(`python3 ${script} publish <bundle> --pr 42`);
    expect(text).not.toContain("python3 scripts/demo-capture.py");
});

// RTK (Apache-2.0 rtk-oss) compresses noisy bash output. The rewrite runs last:
// the publication and review-budget gates judge the command the agent wrote.
function rtkFixture({ exit = 0, rewrite = (c) => `rtk ${c}`, env = {} } = {}) {
    const bin = join(cwd, "rtkbin");
    mkdirSync(bin, { recursive: true });
    const log = join(cwd, "rtk-calls.log");
    writeFileSync(join(bin, "rtk"), `#!${process.execPath}
import { appendFileSync } from "node:fs";
const args = process.argv.slice(2);
appendFileSync(${JSON.stringify(log)}, JSON.stringify({ args, telemetry: process.env.RTK_TELEMETRY_DISABLED }) + "\\n");
const command = args[args.indexOf("--") + 1];
const rewrite = ${rewrite.toString()};
const out = rewrite(command);
if (out !== null) process.stdout.write(out);
process.exit(out === null ? 1 : ${exit});
`, { mode: 0o700 });
    process.env.PATH = `${bin}:${saved.PATH}`;
    process.env.RTK_TELEMETRY_DISABLED = "1";
    process.env.RTK_DB_PATH = join(cwd, "rtk", "history.db");
    delete process.env.ENGINEER_DISABLE_RTK;
    Object.assign(process.env, env);
    return () => (existsSync(log) ? readFileSync(log, "utf8").trim().split("\n").filter(Boolean).map((l) => JSON.parse(l)) : []);
}
const bashCall = async (h, command, ctx = makeCtx({ mode: "print" })) => {
    const input = { command };
    const outcome = await h.tool_call({ toolName: "bash", toolCallId: "r1", input }, ctx);
    return { outcome, input };
};

test("rtk rewrites an allowed bash command in place and marks telemetry off", async () => {
    const calls = rtkFixture();
    const { outcome, input } = await bashCall(load(), "git status");
    expect(outcome).toBeUndefined();
    expect(input.command).toBe("rtk git status");
    expect(calls()).toEqual([{ args: ["rewrite", "--", "git status"], telemetry: "1" }]);
});

test("rtk exit code 3 (defer approval to the host) still rewrites; no rewrite and denials leave the command alone", async () => {
    rtkFixture({ exit: 3 });
    expect((await bashCall(load(), "git status")).input.command).toBe("rtk git status");
    rtkFixture({ rewrite: () => null });
    expect((await bashCall(load(), "echo hi")).input.command).toBe("echo hi");
    rtkFixture({ exit: 2 });
    expect((await bashCall(load(), "git status")).input.command).toBe("git status");
    rtkFixture({ rewrite: (c) => c });
    expect((await bashCall(load(), "rtk git status")).input.command).toBe("rtk git status");
});

test("rtk is skipped when absent, disabled, or private state is not configured", async () => {
    const calls = rtkFixture();
    process.env.ENGINEER_DISABLE_RTK = "1";
    expect((await bashCall(load(), "git status")).input.command).toBe("git status");
    delete process.env.ENGINEER_DISABLE_RTK;
    delete process.env.RTK_DB_PATH;
    expect((await bashCall(load(), "git status")).input.command).toBe("git status");
    process.env.RTK_DB_PATH = join(cwd, "rtk", "history.db");
    process.env.RTK_TELEMETRY_DISABLED = "0";
    expect((await bashCall(load(), "git status")).input.command).toBe("git status");
    process.env.RTK_TELEMETRY_DISABLED = "1";
    process.env.PATH = saved.PATH;
    expect((await bashCall(load(), "git status")).input.command).toBe("git status");
    expect(calls()).toEqual([]);
});

test("a PR merge is judged on the original command before rtk ever sees it", async () => {
    const calls = rtkFixture();
    const declined = await bashCall(load(), "gh pr merge 29 --merge", makeCtx({ confirm: () => false }));
    expect(declined.outcome.block).toBe(true);
    expect(declined.input.command).toBe("gh pr merge 29 --merge");
    expect((await bashCall(load(), "cd . && sudo gh pr merge 29")).outcome.block).toBe(true);
    const approved = await bashCall(load(), "gh pr merge 29 --merge", makeCtx({ confirm: () => true }));
    expect(approved.outcome).toBeUndefined();
    expect(approved.input.command).toBe("gh pr merge 29 --merge");
    expect(confirms).toHaveLength(2);
    expect(calls()).toEqual([]);
});

test("the roborev budget is judged on the original command before rtk ever sees it", async () => {
    const calls = rtkFixture();
    const h = load();
    const first = await bashCall(h, "roborev review --branch --wait");
    expect(first.outcome).toBeUndefined();
    expect(first.input.command).toBe("roborev review --branch --wait");
    const second = await bashCall(h, "git status && roborev review --branch");
    expect(second.outcome.block).toBe(true);
    expect(second.input.command).toBe("git status && roborev review --branch");
    expect(calls()).toEqual([]);
});

test("PR creation and edits keep their command so the PR summary and evidence hooks still match", async () => {
    const calls = rtkFixture();
    for (const command of ["gh pr create --fill", "git push -u origin HEAD && gh pr edit 3 --body-file b.md"]) {
        expect((await bashCall(load(), command)).input.command).toBe(command);
    }
    expect(calls()).toEqual([]);
});

test("a rewrite that would introduce a gated command is discarded", async () => {
    rtkFixture({ rewrite: () => "gh pr merge 29" });
    const { outcome, input } = await bashCall(load(), "git status");
    expect(outcome).toBeUndefined();
    expect(input.command).toBe("git status");
});

test("a failing or hanging rtk leaves the command untouched", async () => {
    rtkFixture({ rewrite: () => { throw new Error("boom"); } });
    expect((await bashCall(load(), "git status")).input.command).toBe("git status");
});

// After `gh pr create` in a Forge workspace the extension reads the workspace targets back and
// says whether Forge links the PR; a missing link or missing tools never invites republishing.
const SYNTHETIC_PR = "https://github.com/example/project/pull/42";
const FORGE_TOOLS = [
    "mcp__kenn_forge__kenn_forge_list_workspace_targets",
    "mcp__kenn_forge__kenn_forge_add_workspace_target",
];
const associationText = async (h, command = "gh pr create --fill") =>
    hintText(await prCreatedRaw(h, command));
const linkedTarget = (source) => ({ id: 0, type: "pr", number: 42, url: SYNTHETIC_PR, state: "open", source, unavailable: false });

test("a PR the workspace lists is reported as verified with its link source", async () => {
    workspaceTargets.body = { targets: [linkedTarget("branch")], kata_available: true };
    const text = await associationText(load(FORGE_TOOLS));
    expect(text).toContain("Verified: Forge workspace ws1 lists " + SYNTHETIC_PR + " (source: branch)");
    expect(text).not.toContain("NOT verified");
});

test("a PR Forge does not list tells the agent to register it and read it back, not to republish", async () => {
    workspaceTargets.body = { targets: [{ ...linkedTarget("branch"), number: 7, url: "https://github.com/example/project/pull/7" }], kata_available: true };
    const text = await associationText(load(FORGE_TOOLS));
    expect(text).toContain("NOT verified");
    expect(text).toContain("not " + SYNTHETIC_PR);
    expect(text).toContain("mcp__kenn_forge__kenn_forge_add_workspace_target");
    expect(text).toContain('url "' + SYNTHETIC_PR + '"');
    expect(text).toContain('provider: "github", owner: "example", name: "project", number: 42');
    expect(text).toContain("mcp__kenn_forge__kenn_forge_list_workspace_targets");
    expect(text).toContain("Do not push or run `gh pr create` again");
});

test("a URL-less target of another repository with the same number is not this PR", async () => {
    const bare = (owner) => ({ id: 0, type: "pr", number: 42, url: "", state: "open", source: "tracked", unavailable: true, repo: { owner, name: "project" } });
    workspaceTargets.body = { targets: [bare("other")], kata_available: true };
    expect(await associationText(load(FORGE_TOOLS))).toContain("NOT verified");
    workspaceTargets.body = { targets: [bare("Example")], kata_available: true };
    expect(await associationText(load(FORGE_TOOLS))).toContain("Verified");
    workspaceTargets.body = { targets: [{ ...bare("example"), repo: undefined }], kata_available: true };
    expect(await associationText(load(FORGE_TOOLS))).toContain("NOT verified");
});

test("hidden or partial Forge target tools count as unavailable", async () => {
    workspaceTargets.body = { targets: [], kata_available: true };
    const hidden = (name) => ({ name, exposure: name.endsWith("list_workspace_targets") ? "hidden" : "direct" });
    const h = {};
    forgeWorkspaceExtension({ on: (n, fn) => { h[n] = fn; }, getAllTools: () => FORGE_TOOLS.map(hidden) });
    expect(hintText(await prCreatedRaw(h))).toContain("not available in this Pi session");
    expect(hintText(await prCreatedRaw(load([FORGE_TOOLS[0]])))).toContain("not available in this Pi session");
});

test("without the Forge target tools the note reports the PR URL as unverified and names the recovery", async () => {
    workspaceTargets.body = { targets: [], kata_available: true };
    const text = await associationText(load(["bash", "read"]));
    expect(text).toContain("NOT verified");
    expect(text).toContain("not available in this Pi session");
    expect(text).toContain("Report the PR URL " + SYNTHETIC_PR);
    expect(text).toContain("local_env.py setup");
    expect(text).toContain("Do not republish");
    expect(text).not.toContain("Register it with");
});

test("an unreadable Forge is reported as unverified and never throws", async () => {
    workspaceTargets = { status: 500, body: {} };
    const text = await associationText(load(FORGE_TOOLS));
    expect(text).toContain("NOT verified");
    expect(text).toContain("could not be read");
    expect(text).toContain("HTTP 500");
});

test("an unset Forge API URL is reported as not configured instead of guessing a port", async () => {
    delete process.env.KENN_FORGE_API_URL;
    expect(forgeApiBaseUrl()).toBeNull();
    const text = await associationText(load(FORGE_TOOLS));
    expect(text).toContain("NOT verified");
    expect(text).toContain("KENN_FORGE_API_URL is not configured");
    expect(workspaceTargets.reads ?? 0).toBe(0);
});

test("the read-back retries until Forge links the branch PR", async () => {
    workspaceTargets.sequence = [{ targets: [], kata_available: true }, { targets: [linkedTarget("branch")], kata_available: true }];
    const text = await associationText(load(FORGE_TOOLS));
    expect(workspaceTargets.reads).toBe(2);
    expect(text).toContain("Verified");
});

test("the association note is skipped outside a workspace, for other commands and when no PR URL printed", async () => {
    const h = load(FORGE_TOOLS);
    expect(await prCreatedRaw(h, "gh pr edit 42 --body x")).toBeUndefined();
    expect(await prCreatedRaw(h, "echo gh pr create")).toBeUndefined();
    const noUrl = await h.tool_result({ toolName: "bash", toolCallId: "p2", input: { command: "gh pr create --fill" },
        content: [{ type: "text", text: "created" }] }, makeCtx({ mode: "print" }));
    expect(noUrl).toBeUndefined();
    rmSync(join(cwd, "AGENTS.override.md"));
    expect(await prCreatedRaw(load(FORGE_TOOLS))).toBeUndefined();
});

test("the workspace policy tells agents to use mktemp and the gh api body fallback", () => {
    expect(FORGE_WORKSPACE_SECTION).toContain("`mktemp`");
    expect(FORGE_WORKSPACE_SECTION).toContain("/tmp/pr.md");
    expect(FORGE_WORKSPACE_SECTION).toContain("gh api -X PATCH repos/OWNER/REPO/pulls/N -F body=@FILE");
});

test("the finishing prompt verifies the PR link and reports an unverified one without republishing", () => {
    for (const text of [FORGE_WORKSPACE_SECTION, FINISHING_BRANCH_OVERRIDE]) {
        expect(text).toContain("kenn_forge_list_workspace_targets");
        expect(text).toContain("unverified");
    }
    expect(FINISHING_BRANCH_OVERRIDE).toContain("do not republish");
});

// The push guard runs repository checks before publication; fixtures model tool results.
function ruffFixture({ exit = 1, output = "tools/x.py:1:1: F401 `os` imported but unused\n", config = "ruff.toml" } = {}) {
    const bin = join(cwd, "ruffbin");
    mkdirSync(bin, { recursive: true });
    const log = join(cwd, "ruff-calls.log");
    writeFileSync(join(bin, "ruff"), `#!${process.execPath}
import { appendFileSync } from "node:fs";
appendFileSync(${JSON.stringify(log)}, JSON.stringify({ args: process.argv.slice(2), cwd: process.cwd() }) + "\\n");
process.stdout.write(${JSON.stringify(output)});
process.exit(${exit});
`, { mode: 0o700 });
    process.env.PATH = `${bin}:${saved.PATH}`;
    if (config) writeFileSync(join(cwd, config), 'select = ["F"]\n');
    return () => (existsSync(log) ? readFileSync(log, "utf8").trim().split("\n").filter(Boolean).map((l) => JSON.parse(l)) : []);
}

test("git push is blocked with ruff's findings when the repository's ruff check fails", async () => {
    const calls = ruffFixture();
    const { outcome } = await bashCall(load(), "git push -u origin HEAD");
    expect(outcome.block).toBe(true);
    expect(outcome.reason).toContain("F401");
    expect(outcome.reason).toContain("ruff check");
    expect(calls()).toHaveLength(1);
    expect(calls()[0].args).toEqual(expect.arrayContaining(["check", "--no-cache"]));
});

test("git push runs when ruff passes or is not configured, but blocks a missing tool", async () => {
    const calls = ruffFixture({ exit: 0, output: "All checks passed!\n" });
    expect((await bashCall(load(), "git push -u origin HEAD")).outcome).toBeUndefined();
    expect(calls()).toHaveLength(1);
    rmSync(join(cwd, "ruff.toml"));
    expect((await bashCall(load(), "git push")).outcome).toBeUndefined();
    expect(calls()).toHaveLength(1);
    ruffFixture({ exit: 1, config: null });
    writeFileSync(join(cwd, "pyproject.toml"), "[tool.ruff.lint]\nselect = ['F']\n");
    expect((await bashCall(load(), "git push")).outcome.block).toBe(true);
    process.env.PATH = "/usr/bin:/bin";
    expect((await bashCall(load(), "git push")).outcome.block).toBe(true);
});

test("a ruff configuration or runtime error blocks the push", async () => {
    ruffFixture({ exit: 2, output: "ruff failed\n" });
    expect((await bashCall(load(), "git push")).outcome.block).toBe(true);
});

test("only real git push commands are checked, through git options, wrappers and bash -c", async () => {
    const calls = ruffFixture();
    mkdirSync(join(cwd, "sub"));
    for (const command of ["git status", "echo git push", "git log --grep push", "git commit -m 'git push'"]) {
        expect((await bashCall(load(), command)).outcome).toBeUndefined();
    }
    expect(calls()).toHaveLength(0);
    for (const command of ["git -c core.x=1 push origin HEAD", "cd sub && git push", "bash -c 'git push'", "timeout 60 git push"]) {
        expect((await bashCall(load(), command)).outcome?.block).toBe(true);
    }
});

test("git -C points the ruff check at that repository", async () => {
    const other = join(cwd, "other");
    mkdirSync(other);
    execFileSync("git", ["init", "-q", "-b", "feature-b", other]);
    const calls = ruffFixture({ config: null });
    writeFileSync(join(other, "ruff.toml"), 'select = ["F"]\n');
    expect((await bashCall(load(), "git -C other push")).outcome.block).toBe(true);
    expect(calls()[0].cwd).toContain("other");
});

test("a cd before nested bash -c shells still points the ruff check at that repository", async () => {
    const other = join(cwd, "other");
    mkdirSync(other);
    execFileSync("git", ["init", "-q", "-b", "feature-b", other]);
    const calls = ruffFixture({ config: null });
    writeFileSync(join(other, "ruff.toml"), 'select = ["F"]\n');
    expect((await bashCall(load(), `cd other && bash -c 'bash -c "git push"'`)).outcome.block).toBe(true);
    expect(calls()[0].cwd).toContain("other");
});

test("every repository a command pushes is checked, not just the first", async () => {
    const first = join(cwd, "repo-a");
    const second = join(cwd, "repo-b");
    for (const dir of [first, second]) {
        mkdirSync(dir);
        execFileSync("git", ["init", "-q", "-b", "feature-b", dir]);
        writeFileSync(join(dir, "ruff.toml"), 'select = ["F"]\n');
    }
    // ruff fails only where a marker file exists
    const bin = join(cwd, "ruffbin");
    mkdirSync(bin, { recursive: true });
    writeFileSync(join(bin, "ruff"), `#!${process.execPath}
import { existsSync } from "node:fs";
if (existsSync("bad")) { console.log("F401 in " + process.cwd()); process.exit(1); }
`, { mode: 0o700 });
    process.env.PATH = `${bin}:${saved.PATH}`;
    writeFileSync(join(second, "bad"), "");
    const { outcome } = await bashCall(load(), "git -C repo-a push && git -C repo-b push");
    expect(outcome.block).toBe(true);
    expect(outcome.reason).toContain("repo-b");
    expect((await bashCall(load(), "git -C repo-a push")).outcome).toBeUndefined();
});

test("explicit lint commands override detection and stop on a failed check", async () => {
    const calls = ruffFixture();
    writeFileSync(join(cwd, ".engineer-lint.json"), JSON.stringify({ commands: [
        [process.execPath, "-e", "process.exit(0)"],
        [process.execPath, "-e", "console.error('custom lint failure'); process.exit(1)"],
    ] }));
    const { outcome } = await bashCall(load(), "git push");
    expect(outcome.block).toBe(true);
    expect(outcome.reason).toContain("custom lint failure");
    expect(calls()).toHaveLength(0);
    writeFileSync(join(cwd, ".engineer-lint.json"), JSON.stringify({ commands: [[process.execPath, "-e", "process.exit(0)"]] }));
    expect((await bashCall(load(), "git push")).outcome).toBeUndefined();
});

test("invalid repository lint configuration blocks publication", async () => {
    writeFileSync(join(cwd, ".engineer-lint.json"), '{"commands":[]}');
    expect((await bashCall(load(), "git push")).outcome.block).toBe(true);
});

function lintToolFixture(program, exit, output = "lint finding") {
    const bin = join(cwd, "lintbin");
    mkdirSync(bin, { recursive: true });
    const log = join(cwd, "lint-calls.json");
    writeFileSync(join(bin, program), `#!${process.execPath}\nimport { writeFileSync } from "node:fs";\nwriteFileSync(${JSON.stringify(log)}, JSON.stringify(process.argv.slice(2)));\nconsole.log(${JSON.stringify(output)});\nprocess.exit(${exit});\n`, { mode: 0o700 });
    process.env.PATH = `${bin}:${saved.PATH}`;
    return () => JSON.parse(readFileSync(log, "utf8"));
}

test("Go modules run golint with failure exit status, or configured golangci-lint", async () => {
    writeFileSync(join(cwd, "go.mod"), "module example.test/lint\n");
    const golint = lintToolFixture("golint", 1);
    expect((await bashCall(load(), "git push")).outcome.block).toBe(true);
    expect(golint()).toEqual(["-set_exit_status", "./..."]);
    writeFileSync(join(cwd, ".golangci.yml"), "version: '2'\n");
    const golangci = lintToolFixture("golangci-lint", 0);
    expect((await bashCall(load(), "git push")).outcome).toBeUndefined();
    expect(golangci()).toEqual(["run", "./..."]);
});

test("package lint uses the repository package manager and reports failures", async () => {
    writeFileSync(join(cwd, "package.json"), JSON.stringify({ packageManager: "pnpm@10.0.0", scripts: { lint: "eslint ." } }));
    const calls = lintToolFixture("pnpm", 1, "eslint finding");
    const { outcome } = await bashCall(load(), "git push");
    expect(outcome.block).toBe(true);
    expect(outcome.reason).toContain("eslint finding");
    expect(calls()).toEqual(["run", "lint"]);
});

test("ENGINEER_DISABLE_LINT_GATE=1 lets the operator bypass checks", async () => {
    const calls = ruffFixture();
    process.env.ENGINEER_DISABLE_LINT_GATE = "1";
    expect((await bashCall(load(), "git push")).outcome).toBeUndefined();
    expect(calls()).toHaveLength(0);
});
