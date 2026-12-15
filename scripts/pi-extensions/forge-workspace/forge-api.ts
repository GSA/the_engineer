import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";

import { ARGON_MODEL } from "./constants.ts";

export const RUNTIME_KEY_LOOKUP_COOLDOWN_MS = 5000;
// Forge launches pi-argon as pi-local.py --model gemini-4-argon; the launch
// arguments are the only per-session signal when the env key is missing.
export const FORGE_HOOK_SOURCE = "kenn-forge-agent-activity";
export const FORGE_HOOK_TIMEOUT_MS = 1500;
// Pi session_start and session_shutdown reasons in Forge's hook vocabulary.
// A fork ends as "clear": Forge treats "other" as a termination signal.
export const SESSION_START_SOURCES: Record<string, string> = { resume: "resume", fork: "fork", new: "clear" };
export const SESSION_END_REASONS: Record<string, string> = { new: "clear", resume: "resume", fork: "clear" };

// LEGACY: before the rename the default launcher was Forge target "pi"; a
// session that was already running under it keeps that key until it restarts.
export const LEGACY_FORGE_PI_TARGET_KEY = "pi";
export const DEFAULT_FORGE_TARGET_KEY = "pi-sonnet";

export function ownForgeTargetKey(): string {
	const configured = (process.env.KENN_FORGE_TARGET_KEY || "").trim();
	if (configured) {
		return configured;
	}
	const args = process.argv.slice(2);
	for (let i = 0; i < args.length; i++) {
		const model = args[i] === "--model" ? args[i + 1] : args[i].startsWith("--model=") ? args[i].slice(8) : undefined;
		if (model !== undefined) {
			return model.trim() === ARGON_MODEL ? "pi-argon" : DEFAULT_FORGE_TARGET_KEY;
		}
	}
	return DEFAULT_FORGE_TARGET_KEY;
}

// Target keys this session may be registered under, best match first. The
// default launcher also matches the legacy "pi" key for sessions started
// before the rename.
export function ownForgeTargetKeys(): string[] {
	const key = ownForgeTargetKey();
	return key === DEFAULT_FORGE_TARGET_KEY ? [key, LEGACY_FORGE_PI_TARGET_KEY] : [key];
}

// The launcher always sets KENN_FORGE_API_URL from the saved port offset; there is no default port to guess.
export function forgeApiBaseUrl(): string | null {
	return process.env.KENN_FORGE_API_URL?.replace(/\/+$/, "") || null;
}

export function readOverrideFile(cwd: string): { path: string; content: string } | null {
	const overridePath = join(cwd, "AGENTS.override.md");
	if (!existsSync(overridePath)) {
		return null;
	}
	try {
		const content = readFileSync(overridePath, "utf8").trim();
		return content ? { path: overridePath, content } : null;
	} catch {
		return null;
	}
}

const PR_URL = /https:\/\/github\.com\/([^\s/]+)\/([^\s/]+)\/pull\/(\d+)/;

export interface PrRef {
	url: string;
	owner: string;
	repo: string;
	number: number;
}

/** The first pull request URL in `gh pr create` output, or null. */
export function prFromOutput(output: string): PrRef | null {
	const match = output.match(PR_URL);
	return match ? { url: match[0], owner: match[1], repo: match[2], number: Number(match[3]) } : null;
}

/** The workspace ID in AGENTS.override.md ("- Workspace ID: abc", optionally backticked). */
export function workspaceIdFrom(text: string): string {
	return text.match(/Workspace ID:\s*`?([0-9A-Za-z_-]+)`?/)?.[1] ?? "";
}
