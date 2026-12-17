import { existsSync } from "node:fs";

import {
	FORGE_HOOK_SOURCE,
	FORGE_HOOK_TIMEOUT_MS,
	RUNTIME_KEY_LOOKUP_COOLDOWN_MS,
	SESSION_END_REASONS,
	SESSION_START_SOURCES,
	forgeApiBaseUrl,
	ownForgeTargetKeys,
	readOverrideFile,
	workspaceIdFrom,
} from "./forge-api.ts";
import { isSubagentProcess } from "./subagents.ts";

const TERMINATION_SIGNALS = ["SIGTERM", "SIGHUP"] as const;

function hookHeaders(runtimeKey: string): Record<string, string> {
	const headers: Record<string, string> = {
		"Content-Type": "application/json",
		"X-Kenn-Forge-Hook-Source": FORGE_HOOK_SOURCE,
	};
	if (runtimeKey) {
		headers["X-Kenn-Forge-Runtime-Session-Key"] = runtimeKey;
	}
	return headers;
}

async function postForgeJson(path: string, runtimeKey: string, body: Record<string, unknown>): Promise<any> {
	const baseUrl = forgeApiBaseUrl();
	if (!baseUrl) {
		return null;
	}
	try {
		const response = await fetch(`${baseUrl}${path}`, {
			method: "POST",
			headers: hookHeaders(runtimeKey),
			body: JSON.stringify(body),
			signal: AbortSignal.timeout(FORGE_HOOK_TIMEOUT_MS),
		});
		return response.ok ? await response.json() : null;
	} catch {
		return null;
	}
}

async function fetchWorkspaceJson(workspaceUrl: string, suffix: string): Promise<any> {
	try {
		const response = await fetch(`${workspaceUrl}${suffix}`, {
			signal: AbortSignal.timeout(FORGE_HOOK_TIMEOUT_MS),
		});
		return response.ok ? await response.json() : null;
	} catch {
		return null;
	}
}

function activeLiveAgentSessions(runtime: any): any[] {
	const sessions = Array.isArray(runtime?.sessions) ? runtime.sessions : [];
	return sessions.filter(
		(item: any) =>
			(item?.kind === "agent" || item?.kind === "acp") &&
			(item?.status === "starting" || item?.status === "running") &&
			typeof item?.key === "string" &&
			item.key.trim(),
	);
}

const sessionFile = (ctx: any): string =>
	typeof ctx?.sessionManager?.getSessionFile === "function" ? ctx.sessionManager.getSessionFile() || "" : "";
const reportable = (ctx: any): boolean => !isSubagentProcess() && ctx?.mode === "tui" && Boolean(sessionFile(ctx));
const saved = (ctx: any): boolean => existsSync(sessionFile(ctx));

export function createForgeHookReporter() {
	let sessionStartContext: string | null = null;
	let sessionStartResolved = false;
	let resolvedRuntimeKey: string | null = null;
	let lastRuntimeKeyLookupMs = 0;
	let heldStart: Record<string, unknown> | null = null;
	const heldPrompts: Record<string, unknown>[] = [];
	let hookQueue: Promise<unknown> = Promise.resolve();
	let agentRunning = false;
	let inputPromptOpen = false;
	let terminatedBySignal = false;
	let signalsWatched = false;

	const markSignal = () => {
		terminatedBySignal = true;
	};

	async function matchTargetRuntimeKey(workspaceUrl: string, live: any[]): Promise<string> {
		for (const targetKey of ownForgeTargetKeys()) {
			const liveOwn = live.filter((item: any) => item?.target_key === targetKey);
			if (liveOwn.length === 1) {
				return liveOwn[0].key.trim();
			}
			if (liveOwn.length > 1) {
				return "";
			}
			const reported = await fetchWorkspaceJson(workspaceUrl, "/agent-sessions");
			const sessions = (Array.isArray(reported?.sessions) ? reported.sessions : []).filter(
				(item: any) => item?.target_key === targetKey && typeof item?.runtime_session_key === "string",
			);
			const active = sessions.find((item: any) => item?.state !== "done") || sessions[0];
			if (active?.runtime_session_key?.trim()) {
				return active.runtime_session_key.trim();
			}
		}
		return "";
	}

	async function resolveRuntimeSessionKey(cwd: string): Promise<string> {
		const envKey = process.env.KENN_FORGE_RUNTIME_SESSION_KEY?.trim() || "";
		if (envKey) return envKey;
		if (resolvedRuntimeKey) return resolvedRuntimeKey;
		if (Date.now() - lastRuntimeKeyLookupMs < RUNTIME_KEY_LOOKUP_COOLDOWN_MS) return "";

		const workspaceId = workspaceIdFrom(readOverrideFile(cwd)?.content || sessionStartContext || "");
		const baseUrl = forgeApiBaseUrl();
		if (!workspaceId || !baseUrl) return "";

		lastRuntimeKeyLookupMs = Date.now();
		const workspaceUrl = `${baseUrl}/api/v1/workspaces/${encodeURIComponent(workspaceId)}`;
		const runtime = await fetchWorkspaceJson(workspaceUrl, "/runtime");
		const key = await matchTargetRuntimeKey(workspaceUrl, activeLiveAgentSessions(runtime));
		if (key) resolvedRuntimeKey = key;
		return key;
	}

	async function sendHook(ctx: any, payload: Record<string, unknown>): Promise<void> {
		const runtimeKey = await resolveRuntimeSessionKey(ctx.cwd);
		if (!runtimeKey) return;
		await postForgeJson("/api/v1/agent-hooks/pi", runtimeKey, {
			session_id: ctx.sessionManager.getSessionId(),
			cwd: ctx.cwd,
			transcript_path: sessionFile(ctx),
			...payload,
		});
	}

	function reportHook(ctx: any, payload: Record<string, unknown> | null, hold = false): Promise<unknown> {
		if (!reportable(ctx)) return hookQueue;
		hookQueue = hookQueue.then(async () => {
			if (!saved(ctx)) {
				if (hold && payload) heldPrompts.push(payload);
				return;
			}
			if (heldStart) {
				const start = heldStart;
				heldStart = null;
				await sendHook(ctx, start);
			}
			for (const prompt of heldPrompts.splice(0)) {
				await sendHook(ctx, prompt);
			}
			if (payload) {
				await sendHook(ctx, payload);
			}
		});
		return hookQueue;
	}

	async function ensureSessionStart(ctx: any): Promise<void> {
		if (sessionStartResolved || isSubagentProcess()) return;
		sessionStartResolved = true;
		const data = await postForgeJson("/api/v1/agent-hooks/claude", "", {
			session_id: "forge-workspace-context",
			cwd: ctx.cwd,
			hook_event_name: "SessionStart",
			source: "startup",
		});
		const additional = data?.hook_output?.hookSpecificOutput?.additionalContext;
		if (typeof additional === "string" && additional.trim()) {
			sessionStartContext = additional.trim();
		}
	}

	return {
		ensureSessionStart,
		reportHook,
		sessionStartContext: () => sessionStartContext,
		isForgeWorkspace: (cwd: string): boolean => Boolean(readOverrideFile(cwd) || sessionStartContext),
		hasHeldEvents: (): boolean => Boolean(heldStart || heldPrompts.length > 0),

		async onSessionStart(event: any, ctx: any): Promise<void> {
			await ensureSessionStart(ctx);
			if (!reportable(ctx)) return;
			const reason = String(event?.reason || "startup");
			const source = SESSION_START_SOURCES[reason] || (saved(ctx) ? "resume" : "startup");
			heldStart = { hook_event_name: "SessionStart", source };
			if (!signalsWatched) {
				signalsWatched = true;
				for (const signal of TERMINATION_SIGNALS) process.on(signal, markSignal);
			}
			await reportHook(ctx, null);
		},

		async onBeforeAgentStart(ctx: any): Promise<void> {
			await ensureSessionStart(ctx);
			agentRunning = true;
			void reportHook(ctx, { hook_event_name: "UserPromptSubmit" }, true);
		},

		onUiPromptStart(ctx: any): void {
			if (!agentRunning) return;
			inputPromptOpen = true;
			void reportHook(ctx, { hook_event_name: "Notification", notification_type: "elicitation_dialog" });
		},

		onUiPromptEnd(ctx: any): void {
			if (!inputPromptOpen) return;
			inputPromptOpen = false;
			if (agentRunning) {
				void reportHook(ctx, { hook_event_name: "PostToolUse" });
			}
		},

		async onAgentSettled(ctx: any): Promise<void> {
			agentRunning = false;
			inputPromptOpen = false;
			await reportHook(ctx, { hook_event_name: "Stop" });
		},

		async onSessionShutdown(event: any, ctx: any): Promise<void> {
			await Promise.resolve();
			if (signalsWatched) {
				signalsWatched = false;
				for (const signal of TERMINATION_SIGNALS) process.off(signal, markSignal);
			}
			const reason =
				event?.reason === "quit" && terminatedBySignal
					? "other"
					: SESSION_END_REASONS[String(event?.reason || "")];
			await reportHook(ctx, reason ? { hook_event_name: "SessionEnd", reason } : null);
		},
	};
}
