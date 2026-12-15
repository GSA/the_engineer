import { forgeApiBaseUrl, readOverrideFile } from "./forge-api.ts";
import { createsPr } from "./pr-evidence.ts";

export const LIST_TARGETS_TOOL = "mcp__kenn_forge__kenn_forge_list_workspace_targets";
export const ADD_TARGET_TOOL = "mcp__kenn_forge__kenn_forge_add_workspace_target";
const PR_URL = /https:\/\/github\.com\/([^\s/]+)\/([^\s/]+)\/pull\/(\d+)/;
const READ_TIMEOUT_MS = 3000;
// Forge links the branch PR a moment after `gh pr create`, so the read-back retries briefly.
const readBackDelayMs = (): number => Number(process.env.ENGINEER_FORGE_READBACK_DELAY_MS ?? 1000);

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

export type Association =
	| { state: "linked"; source: string; url: string }
	| { state: "missing"; others: number }
	| { state: "unreadable"; reason: string };

// A listed target is this PR when its URL matches. A target with no URL (provider metadata
// unavailable) matches only on the same repository and number: numbers repeat across repositories.
function sameTarget(item: any, pr: PrRef): boolean {
	if (item?.url) return item.url === pr.url;
	const same = (a: unknown, b: string) => String(a ?? "").toLowerCase() === b.toLowerCase();
	return item?.number === pr.number && same(item?.repo?.owner, pr.owner) && same(item?.repo?.name, pr.repo);
}

/** Reads the workspace targets Forge reports and looks for this PR. Never throws. */
export async function readAssociation(workspaceId: string, pr: PrRef, tries = 3, delayMs = readBackDelayMs()): Promise<Association> {
	const baseUrl = forgeApiBaseUrl();
	if (!baseUrl) return { state: "unreadable", reason: "KENN_FORGE_API_URL is not configured" };
	let outcome: Association = { state: "unreadable", reason: "not attempted" };
	for (let attempt = 0; attempt < tries; attempt++) {
		if (attempt > 0) await new Promise((resolve) => setTimeout(resolve, delayMs));
		try {
			const response = await fetch(`${baseUrl}/api/v1/workspaces/${encodeURIComponent(workspaceId)}/targets`, {
				signal: AbortSignal.timeout(READ_TIMEOUT_MS),
			});
			if (!response.ok) {
				outcome = { state: "unreadable", reason: `Forge answered HTTP ${response.status}` };
				continue;
			}
			const payload: any = await response.json();
			const targets: any[] = Array.isArray(payload?.targets) ? payload.targets : [];
			const prs = targets.filter((item) => item?.type === "pr");
			const hit = prs.find((item) => sameTarget(item, pr));
			if (hit) return { state: "linked", source: String(hit.source ?? "unknown"), url: String(hit.url || pr.url) };
			outcome = { state: "missing", others: prs.length };
		} catch (error: any) {
			outcome = { state: "unreadable", reason: String(error?.message ?? error) };
		}
	}
	return outcome;
}

/** The note appended to the `gh pr create` result; every branch keeps the PR URL and forbids republishing. */
export function associationNote(pr: PrRef, workspaceId: string, result: Association, toolsAvailable: boolean): string {
	const lines = ["", "## Forge PR association"];
	if (result.state === "linked") {
		lines.push(`Verified: Forge workspace ${workspaceId} lists ${pr.url} (source: ${result.source}).`);
		return lines.join("\n");
	}
	const why =
		result.state === "missing"
			? `Forge lists ${result.others} PR target(s) for workspace ${workspaceId}, but not ${pr.url}.`
			: `Forge targets could not be read for workspace ${workspaceId} (${result.reason}).`;
	lines.push(`NOT verified: ${why}`);
	if (toolsAvailable) {
		lines.push(
			`Register it with \`${ADD_TARGET_TOOL}\` (workspace_id ${workspaceId}, url "${pr.url}", item {type: "pr", provider: "github", owner: "${pr.owner}", name: "${pr.repo}", number: ${pr.number}}), then read it back with \`${LIST_TARGETS_TOOL}\`.`,
		);
	} else {
		lines.push(
			`The Forge target tools are not available in this Pi session (\`${LIST_TARGETS_TOOL}\` is not loaded). Do not republish. Report the PR URL ${pr.url} and state that the Forge workspace link is unverified. Operator recovery: \`python3 scripts/local_env.py accept\`, then rerun \`python3 scripts/local_env.py setup\` and restart Pi (docs/advanced.md#forge-pr-association).`,
		);
	}
	lines.push("Do not push or run `gh pr create` again: the PR exists. Hand off with the PR URL and the unverified link state.");
	return lines.join("\n");
}

/**
 * After a successful `gh pr create` in a Forge workspace, read back whether Forge links the PR.
 * Fails open: returns null when the command is not a PR creation or no PR URL was printed.
 */
export async function prAssociationNote(
	command: string,
	output: string,
	cwd: string,
	toolNames: string[] | null,
): Promise<string | null> {
	if (!createsPr(command)) return null;
	const pr = prFromOutput(output);
	const workspaceId = workspaceIdFrom(readOverrideFile(cwd)?.content ?? "");
	if (!pr || !workspaceId) return null;
	const result = await readAssociation(workspaceId, pr);
	const toolsAvailable = toolNames === null || [LIST_TARGETS_TOOL, ADD_TARGET_TOOL].every((name) => toolNames.includes(name));
	return associationNote(pr, workspaceId, result, toolsAvailable);
}
