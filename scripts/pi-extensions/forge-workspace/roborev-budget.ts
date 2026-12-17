import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import { tryExec } from "./exec.ts";
import { walkCommands } from "./shell.ts";

// ---- Bounded roborev review loops ------------------------------------------
// One full-branch review per workspace branch; fix passes cover only the
// original findings; a repeated or widened review escalates to the human.

const ROBOREV_VALUE_FLAGS = new Set([
	"--agent", "--base", "--model", "--panel", "--provider", "--reasoning", "--repo", "--sha",
	"--since", "--spec", "--plan", "--type", "--min-severity", "--server",
]);
const currentBranch = (cwd: string): string => tryExec("git", ["-C", cwd, "symbolic-ref", "--short", "HEAD"]) ?? "";

const BUDGET_FILE = "forge-roborev-budget.json";
export const REVIEW_LOOP_PROMPT =
	"Review loop self-check: Pi flagged a possible roborev review loop on this branch. Stop and assess whether you are in a review loop and need a human. Do not run further reviews or fix passes. Summarize the open findings (job IDs, severity, location, disposition) and hand off by PR comment, Forge or Kata. The stop applies to reviewing, not publishing: never leave completed work only on a local branch. When every remaining finding is out of scope, stale or disputed (dispositions recorded with `roborev respond <job>`), push the workspace branch (`git push -u origin HEAD`), create or update the PR (`gh pr create` / `gh pr edit`) and summarize the dispositions in it for the owner. When a confirmed task-scoped medium/high/critical defect is unresolved, still push the branch and open or update the PR as a draft (`gh pr create --draft`, or a comment on the existing PR) that names the defect. Then wait for the human.";

type RoborevKind = "branch" | "loop" | "narrow" | "other";

// Classify each roborev invocation in a shell command. A full-branch review
// (--branch, --since or a commit range), `refine` and an unscoped `fix` widen
// the review; `review <sha>`, `--dirty` and `fix <job>` stay narrow.
export function roborevInvocations(command: string): RoborevKind[] {
	const kinds: RoborevKind[] = [];
	for (const { program, args: rest } of walkCommands(command)) {
		if (!/(^|\/)roborev$/.test(program)) continue;
		let i = 0;
		while (i < rest.length && rest[i].startsWith("-")) i += ROBOREV_VALUE_FLAGS.has(rest[i]) ? 2 : 1;
		const sub = rest[i];
		const args = rest.slice(i + 1);
		const positional: string[] = [];
		let branch = false;
		for (let j = 0; j < args.length; j++) {
			const arg = args[j];
			if (arg === "--branch" || arg.startsWith("--branch=") || arg === "--since" || arg.startsWith("--since=")) branch = true;
			// A two- or three-dot ref (positional or --sha) names a range.
			if (arg.startsWith("--sha=") && arg.includes("..")) branch = true;
			if (arg.startsWith("-")) {
				if (ROBOREV_VALUE_FLAGS.has(arg)) {
					j++;
					if (arg === "--sha" && args[j]?.includes("..")) branch = true;
				}
			} else {
				positional.push(arg);
				if (arg.includes("..")) branch = true;
			}
		}
		if (sub === "refine") kinds.push("loop");
		else if (sub === "fix") kinds.push(positional.some((arg) => /^\d+$/.test(arg)) ? "narrow" : "loop");
		else if (sub === "review") kinds.push(branch || positional.length > 1 ? "branch" : "narrow");
		else kinds.push("other");
	}
	return kinds;
}

export type ReviewFinding = { severity: string; path: string; problem: string };
// Job ID shown by `roborev show [--job] <id>`, or 0.
export function showJobId(command: string): number {
	for (const { program, args: [sub = "", ...rest] } of walkCommands(command)) {
		if (/(^|\/)roborev$/.test(program) && sub === "show") {
			const id = rest.find((arg) => /^\d+$/.test(arg));
			return id ? Number(id) : 0;
		}
	}
	return 0;
}

type ReviewBudget = {
	branchReviews: number;
	branchJob: number;
	fixJobs: number[];
	originalsRecorded: boolean;
	originals: ReviewFinding[];
	escalation: string;
	ownerFindings: ReviewFinding[];
};

export function parseReviewFindings(text: string): ReviewFinding[] {
	return text
		.split(/^###\s+\d+\.\s+/m)
		.slice(1)
		.map((block) => ({
			severity: (block.match(/^\s*(\w+)/)?.[1] ?? "").toLowerCase(),
			path: block.match(/\*\*Location:\*\*\s*`?([^\s`:,]+)/)?.[1] ?? "",
			problem: (block.match(/\*\*Problem:\*\*\s*([\s\S]*?)(?=\n\s*\*\*\w+:\*\*|$)/)?.[1] ?? "").trim().slice(0, 400),
		}));
}

export const isReviewText = (text: string): boolean => /^###\s+\d+\.\s+\w+/m.test(text) || /\*\*Agent assessment/.test(text) || /^##\s+Summary/m.test(text);
export const actionable = (finding: ReviewFinding): boolean => ["critical", "high", "medium"].includes(finding.severity);

function words(text: string): Set<string> {
	return new Set(text.toLowerCase().match(/[a-z0-9_]{4,}/g) ?? []);
}

export function sameFinding(a: ReviewFinding, b: ReviewFinding): boolean {
	if (!a.path || a.path !== b.path) return false;
	const left = words(a.problem);
	const right = words(b.problem);
	let shared = 0;
	for (const word of left) if (right.has(word)) shared++;
	const union = left.size + right.size - shared;
	return union === 0 || shared / union >= 0.4;
}

function emptyBudget(): ReviewBudget {
	return { branchReviews: 0, branchJob: 0, fixJobs: [], originalsRecorded: false, originals: [], escalation: "", ownerFindings: [] };
}

// Budget state lives in the worktree's git directory, keyed by branch, so it
// survives reloads, resumes, new sessions and skill transitions.
export function createBudgetStore() {
	const memory = new Map<string, ReviewBudget>();
	const location = (cwd: string): { file: string; branch: string } => {
		// Not a git checkout: keep the count in memory.
		const gitDir = tryExec("git", ["-C", cwd, "rev-parse", "--absolute-git-dir"]) ?? "";
		return { file: gitDir ? join(gitDir, BUDGET_FILE) : "", branch: currentBranch(cwd) || "(detached)" };
	};
	const readAll = (file: string): Record<string, ReviewBudget> => {
		try {
			return JSON.parse(readFileSync(file, "utf8"));
		} catch {
			return {};
		}
	};
	return {
		read(cwd: string): ReviewBudget {
			const { file, branch } = location(cwd);
			const stored = file ? readAll(file)[branch] : memory.get(`${cwd}\0${branch}`);
			return { ...emptyBudget(), ...(stored ?? {}) };
		},
		write(cwd: string, update: (budget: ReviewBudget) => void): ReviewBudget {
			const { file, branch } = location(cwd);
			const all = file ? readAll(file) : {};
			const budget: ReviewBudget = { ...emptyBudget(), ...((file ? all[branch] : memory.get(`${cwd}\0${branch}`)) ?? {}) };
			update(budget);
			if (file) {
				all[branch] = budget;
				writeFileSync(file, JSON.stringify(all, null, 2), { mode: 0o600 });
			} else {
				memory.set(`${cwd}\0${branch}`, budget);
			}
			return budget;
		},
	};
}

export type BudgetStore = ReturnType<typeof createBudgetStore>;

export async function guardReviewBudget(
	budgets: BudgetStore,
	command: string,
	ctx: any,
): Promise<{ block: true; reason: string } | undefined> {
	const kinds = roborevInvocations(command);
	const wide = kinds.filter((kind) => kind === "branch").length;
	const loops = kinds.filter((kind) => kind === "loop").length;
	if (wide + loops === 0) {
		return undefined;
	}
	const budget = budgets.read(ctx.cwd);
	if (loops === 0 && budget.branchReviews + wide <= 1) {
		budgets.write(ctx.cwd, (state) => {
			state.branchReviews += wide;
		});
		return undefined;
	}
	const detail = loops
		? "`roborev refine` and unscoped `roborev fix` loop over the whole branch"
		: "the one full-branch review for this branch is spent";
	if (ctx.hasUI && (await ctx.ui.confirm("Another roborev review pass? Possible review loop; human approval required", command))) {
		budgets.write(ctx.cwd, (state) => {
			state.branchReviews += wide;
			state.escalation = "";
		});
		return undefined;
	}
	budgets.write(ctx.cwd, (state) => {
		state.escalation = state.escalation || "A further full-branch review or review loop was blocked.";
	});
	return {
		block: true,
		reason: `roborev review budget: ${detail}. Stop and assess whether you are in a review loop and need a human. Verify fixes against the original findings only (\`roborev respond <job>\` dispositions plus targeted tests, or \`roborev review <sha>\` of the fix commit), summarize open findings, and hand off by PR comment, Forge or Kata. A human can approve another pass in the Pi UI.`,
	};
}

// Record the first review's findings; screen fix-commit reviews against them.
// Output is processed even when bash reports a nonzero exit, because a
// completed failing review exits 1.
export function screenReviewResult(budgets: BudgetStore, command: string, text: string, cwd: string): string | null {
	const kinds = roborevInvocations(command);
	const wide = kinds.includes("branch");
	const narrow = kinds.includes("narrow") && !wide;
	const enqueued = Number(text.match(/Enqueued job (\d+)/)?.[1] ?? 0);
	let budget = budgets.read(cwd);
	if (enqueued && budget.branchReviews >= 1) {
		budget = budgets.write(cwd, (state) => {
			if (wide && !state.branchJob) state.branchJob = enqueued;
			else if (narrow && !state.fixJobs.includes(enqueued)) state.fixJobs.push(enqueued);
		});
	}
	if (!isReviewText(text) || budget.branchReviews < 1) {
		return null;
	}
	const shown = showJobId(command);
	const found = parseReviewFindings(text).filter(actionable);
	const isFixReview = narrow || (shown > 0 && budget.fixJobs.includes(shown));
	if (!budget.originalsRecorded && !isFixReview && (wide || shown > 0)) {
		budgets.write(cwd, (state) => {
			state.originalsRecorded = true;
			state.originals = found;
		});
		return null;
	}
	const fixShown = shown > 0 ? budget.fixJobs.includes(shown) : true;
	if (!budget.originalsRecorded || !isFixReview || !fixShown || found.length === 0) {
		return null;
	}
	const recurring = found.filter((item) => budget.originals.some((original) => sameFinding(item, original)));
	const outside = found.filter((item) => !recurring.includes(item));
	const lines = ["", "## Pi review-loop guard"];
	if (outside.length) {
		lines.push(
			`${outside.length} medium-or-higher finding(s) on this fix commit are outside the original findings (${outside.map((item) => item.path || "unknown location").join(", ")}). Do not action them: record them with \`roborev respond <job>\` and hand them to the owner.`,
		);
	}
	if (recurring.length) {
		lines.push(`${recurring.length} finding(s) are recurring from the original review (${recurring.map((item) => item.path).join(", ")}): the fix did not resolve them.`);
	}
	lines.push(REVIEW_LOOP_PROMPT);
	budgets.write(cwd, (state) => {
		state.ownerFindings.push(...outside);
		state.escalation = recurring.length ? "A finding recurred on a fix commit." : "A fix-commit review raised new findings.";
	});
	return lines.join("\n");
}
