import { readOverrideFile } from "./forge-api.ts";
import { createForgeHookReporter } from "./forge-hooks.ts";
import { prAssociationNote } from "./pr-association.ts";
import { prEvidenceNote } from "./pr-evidence.ts";
import { extractResultText, summarizePrWithGemini } from "./pr-summary.ts";
import {
	BRAINSTORMING_OVERRIDE,
	FINISHING_BRANCH_OVERRIDE,
	WRITING_PLANS_OVERRIDE,
	applyWorkspacePromptContext,
} from "./prompts.ts";
import { humanOnlyPublication, writesPrDescription } from "./publication-guard.ts";
import { recoveryHint } from "./recovery.ts";
import { createBudgetStore, guardReviewBudget, screenReviewResult } from "./roborev-budget.ts";
import { rtkRewrite } from "./rtk.ts";
import { lintPushFailure } from "./lint-gate.ts";
import { isSubagentProcess, isolateWritingSubagents } from "./subagents.ts";
import { containsBootstrap, readSkillName } from "./superpowers.ts";

export { humanOnlyPublication } from "./publication-guard.ts";
export { recoveryHint } from "./recovery.ts";
export { rtkRewrite } from "./rtk.ts";
export { parseReviewFindings, roborevInvocations } from "./roborev-budget.ts";
export { isolateWritingSubagents } from "./subagents.ts";

const SKILL_OVERRIDES: Record<string, string> = {
	brainstorming: BRAINSTORMING_OVERRIDE,
	"writing-plans": WRITING_PLANS_OVERRIDE,
	"finishing-a-development-branch": FINISHING_BRANCH_OVERRIDE,
};

// Names of the tools this session can reach (hidden or withdrawn ones excluded), or null when the
// host cannot list them (then nothing is claimed missing).
function registeredToolNames(pi: any): string[] | null {
	try {
		const tools = typeof pi?.getAllTools === "function" ? pi.getAllTools() : null;
		return Array.isArray(tools)
			? tools.filter((tool: any) => tool?.exposure !== "hidden").map((tool: any) => String(tool?.name ?? ""))
			: null;
	} catch {
		return null;
	}
}

function appendTextContent(event: any, texts: string[], preserveStructured = false): Record<string, unknown> {
	const content = [
		...(Array.isArray(event?.content) ? event.content : []),
		...texts.map((text) => ({ type: "text", text })),
	];
	if (preserveStructured && event?.structuredContent !== undefined) {
		return { content, structuredContent: event.structuredContent };
	}
	return { content };
}

export default function forgeWorkspaceExtension(pi: any): void {
	const budgets = createBudgetStore();
	const hooks = createForgeHookReporter();
	const pendingPrCommands = new Map<string, string>();

	async function guardBashToolCall(event: any, command: string, ctx: any): Promise<{ block: true; reason: string } | undefined> {
		const action = humanOnlyPublication(command);
		if (action) {
			if (ctx.hasUI && (await ctx.ui.confirm("Merge a pull request? Human approval required", command))) {
				return undefined;
			}
			return {
				block: true,
				reason: `${action} is human-controlled: the human must merge the pull request, or approve it in the Pi UI`,
			};
		}
		// Gates see the command the agent wrote; RTK compression is the last step.
		const blocked = await guardReviewBudget(budgets, command, ctx);
		if (blocked) {
			return blocked;
		}
		const lint = lintPushFailure(command, ctx.cwd);
		if (lint) {
			return {
				block: true,
				reason: `Repository lint checks failed. Fix the findings or required tool setup, rerun the checks, commit the fix, then push again. Report unresolved blockers to the owner; keep the lint gate enabled:\n${lint}`,
			};
		}
		const compact = rtkRewrite(command);
		if (compact) {
			event.input.command = compact;
		}
		return undefined;
	}

	pi.on("session_start", async (event: any, ctx: any) => {
		await hooks.onSessionStart(event, ctx);
	});

	// Pi has appended the turn's user message by the first model call.
	pi.on("context", async (event: any, ctx: any) => {
		if (isSubagentProcess() && Array.isArray(event?.messages)) {
			const filtered = event.messages.filter((msg: any) => !containsBootstrap(msg));
			if (filtered.length !== event.messages.length) {
				return { messages: filtered };
			}
		}
		if (hooks.hasHeldEvents()) {
			void hooks.reportHook(ctx, null);
		}
	});

	pi.on("before_agent_start", async (event: any, ctx: any) => {
		await hooks.onBeforeAgentStart(ctx);
		applyWorkspacePromptContext(
			event,
			ctx.cwd,
			readOverrideFile(ctx.cwd),
			hooks.sessionStartContext(),
			budgets.read(ctx.cwd).escalation,
			isSubagentProcess(),
		);
	});

	pi.on("tool_call", async (event: any, ctx: any) => {
		if (event?.toolName === "subagent") {
			if (!isSubagentProcess() && hooks.isForgeWorkspace(ctx.cwd)) {
				isolateWritingSubagents(event.input);
			}
			return undefined;
		}
		const command = event?.toolName === "bash" ? event?.input?.command : undefined;
		if (typeof command !== "string") {
			return undefined;
		}
		return guardBashToolCall(event, command, ctx);
	});

	pi.on("tool_execution_start", async (event: any, ctx: any) => {
		if (
			event?.toolName === "bash" &&
			typeof event?.toolCallId === "string" &&
			typeof event?.args?.command === "string" &&
			writesPrDescription(event.args.command)
		) {
			pendingPrCommands.set(event.toolCallId, event.args.command);
		}
		void hooks.reportHook(ctx, { hook_event_name: "PreToolUse", tool_name: event?.toolName || "" });
	});

	pi.on("tool_execution_end", async (event: any, ctx: any) => {
		const hadPrCommand = typeof event?.toolCallId === "string" && pendingPrCommands.delete(event.toolCallId);
		void hooks.reportHook(ctx, { hook_event_name: "PostToolUse", tool_name: event?.toolName || "" });
		if (hadPrCommand && !event?.isError && !isSubagentProcess() && hooks.isForgeWorkspace(ctx.cwd)) {
			await summarizePrWithGemini(ctx.cwd, extractResultText(event?.result), ctx.modelRegistry);
		}
	});

	pi.on("ui_prompt_start", async (_event: any, ctx: any) => {
		hooks.onUiPromptStart(ctx);
	});

	pi.on("ui_prompt_end", async (_event: any, ctx: any) => {
		hooks.onUiPromptEnd(ctx);
	});

	pi.on("agent_settled", async (_event: any, ctx: any) => {
		await hooks.onAgentSettled(ctx);
	});

	pi.on("session_shutdown", async (event: any, ctx: any) => {
		await hooks.onSessionShutdown(event, ctx);
	});

	pi.on("tool_result", async (event: any, ctx: any) => {
		const command = event?.toolName === "bash" && typeof event?.input?.command === "string" ? event.input.command : null;
		if (command) {
			const note = screenReviewResult(budgets, command, extractResultText(event), ctx.cwd);
			if (note) return appendTextContent(event, [note]);
		}
		if (command && !event?.isError && !isSubagentProcess()) {
			const output = extractResultText(event);
			const notes = [
				prEvidenceNote(command, output, ctx.cwd),
				hooks.isForgeWorkspace(ctx.cwd)
					? await prAssociationNote(command, output, ctx.cwd, registeredToolNames(pi))
					: null,
			].filter((item): item is string => Boolean(item));
			if (notes.length) return appendTextContent(event, notes);
		}
		if (event?.isError) {
			const hint = recoveryHint(String(event?.toolName ?? ""), event?.input, extractResultText(event), ctx.cwd);
			if (hint) return appendTextContent(event, [hint]);
		}
		if (isSubagentProcess() || event?.toolName !== "read" || event?.isError || !hooks.isForgeWorkspace(ctx.cwd)) {
			return undefined;
		}
		const skill = readSkillName(String(event?.input?.path ?? ""), extractResultText(event));
		const overrideText = (skill && SKILL_OVERRIDES[skill]) || null;
		return overrideText ? appendTextContent(event, [overrideText], true) : undefined;
	});
}
