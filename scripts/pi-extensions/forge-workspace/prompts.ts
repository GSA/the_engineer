
import { join } from "node:path";

import { REVIEW_LOOP_PROMPT } from "./roborev-budget.ts";

export const PR_DESCRIPTION_GUIDANCE = [
	"Choose PR description length and structure from the meaningful changes and reviewer needs, not file or line counts.",
	"A focused fix or mechanical change can be a short paragraph, even across many files.",
	"For independent changes, use bullets or sections only when they help explain behavior, rationale, compatibility, or operational impact.",
	"There is no required paragraph, heading, or bullet count; do not pad the description or repeat the overview.",
	"Preserve actionable limitations, migration requirements, and approval gates; omit boilerplate and raw test transcripts.",
].join(" ");

export const FORGE_WORKSPACE_SECTION = [
	"Kenn Forge Workspace Execution & Completion Policy:",
	"- This session is running inside an autonomous Kenn Forge workspace.",
	"- Unless a genuine blocking requirement ambiguity cannot be resolved from the repository or Kata/issue description, do NOT stop after `brainstorming` or `writing-plans` to wait for human approval of a classification, design, written spec, implementation plan, or execution method.",
	"- Keep working specs and plans where the contract says, never under `docs/superpowers/`, and execute the plan directly with TDD.",
	"- Other workspaces edit the same `main` in parallel, so follow the contract's shared-doc rule (new file for a new capability; keep progress in Kata and the PR). Before final verification and the branch review, `git fetch origin` and merge `origin/main` into the branch (an additive merge commit, no rebase), keeping main's text for shared-doc lines you did not need to change.",
	"- Apply the coder contract's bounded roborev delivery policy and dispositions. Pausing for an unresolved task-scoped medium/high/critical defect never leaves work only on a local branch: push the feature branch and open or update a draft PR. Reloads, resumes, and skill transitions reuse the same review/fix allowance and recorded evidence.",
	"- Pi enforces the review budget: it blocks a second `roborev review --branch` (or `--since`, `roborev refine`, unscoped `roborev fix`) on this branch unless the human confirms in the Pi UI, and the count survives reloads and resumes. A fix pass addresses only the findings recorded in the first review; verify with `roborev respond <job>` dispositions plus targeted tests, or at most `roborev review <sha>` of the fix commit itself. Findings on a fix commit outside the originals are recorded for the owner, not actioned. When Pi flags a possible review loop, follow its self-check prompt: stop reviewing, hand off by PR comment, Forge or Kata, and still push the workspace branch and create or update the PR (a draft when a confirmed task-scoped defect is unresolved).",
	"- Before every push or PR create/update, apply the coder contract's CI lint rule in each repository being delivered. Run its lint, format-check and static-analysis commands with its pinned tools on the final tree, including after merging `origin/main` or fixing review findings. Record commands and results in the PR or Kata. Resolve failures before ready-for-review publication; report missing tools or unresolved failures as blockers and use a draft PR only for handoff. Tests, Engineer preflight and automatic lint detection do not replace the repository's full lint checks.",
	"- Before pushing, run `python3 scripts/workflow-gates.py preflight` (or `./engineer preflight`) once and act on its `next_steps`; exit 1 means blocked, except that an open review finding never blocks pushing the feature branch and opening or updating a draft PR after a review-loop stop.",
	"- When implementation and verification are complete, do NOT ask whether to merge locally, keep the branch or discard work. Push the workspace branch (`git push -u origin HEAD`) and create or update the GitHub pull request (`gh pr create` / `gh pr edit`); this is pre-authorized.",
	"- Forge gives this workspace a private `TMPDIR`; make scratch files and PR bodies with `mktemp` and never reuse a fixed name such as `/tmp/pr.md` (other workspaces share `/tmp`). If `gh pr edit` fails (for example a Projects (classic) GraphQL deprecation error), update the body with `gh api -X PATCH repos/OWNER/REPO/pulls/N -F body=@FILE`.",
	"- Make every edit and commit inside this workspace worktree on its branch. Changes another repository needs go on a feature branch there (never its `main` checkout) with a PR.",
	`- ${PR_DESCRIPTION_GUIDANCE} The automatic PR formatter uses the same guidance after \`gh pr create\` / \`gh pr edit\`.`,
	"- Subagents are optional; use them only when the task benefits. In this workspace Pi launches `worker` and `delegate` subagents (and `parallel` fan-outs that include them) in managed worktrees under the Pi agent dir unless the call sets `worktree` itself; `scout`, `oracle` and `reviewer` run in place. In a `workflow: true` script, set `worktree: true` on each writing child yourself. Commit or stash first: an isolated launch refuses a dirty or untracked checkout. The result lists each child's patch and a `Worktree handoff` JSON; land each changed patch on the workspace branch with `git apply --3way <patch>`, review, test and commit it yourself. When the handoff does not report `cleanup complete` (for example after an async or failed run), remove leftovers with `git worktree remove <path>` and `git branch -D <branch>` from `git worktree list`.",
	"- Forge links the workspace branch's PR to this workspace automatically. Register PRs in other repositories or extra stacked PRs with `mcp__kenn_forge__kenn_forge_add_workspace_target`, and worked GitHub issues or Kata tasks with it or `mcp__kenn_forge__kenn_forge_add_workspace_kata_target` (using `mcp__kenn_forge__kenn_forge_list_repos` if needed to look up `platform_repo_id`), then confirm with `mcp__kenn_forge__kenn_forge_list_workspace_targets`.",
	"- After `gh pr create` Pi reads the workspace's targets back and appends a `Forge PR association` note. Report the PR as handed off only once it says Verified. If it says NOT verified, or the Forge target tools are not loaded in this session, report the PR URL and that the Forge workspace link is unverified; do not republish (no second push or `gh pr create`).",
].join("\n");

export const BRAINSTORMING_OVERRIDE = [
	"",
	"## Kenn Forge Workspace Override (Active)",
	"",
	"You are running inside an autonomous Kenn Forge workspace.",
	"- Unless a genuine blocking requirement ambiguity cannot be resolved from the codebase or Kata/issue specification, `<HARD-GATE>` is satisfied by the workspace launch prompt: do **NOT** stop and wait for human approval of your design or design doc.",
	"- Do **NOT** open with questions, including why the work is wanted: the workspace launch prompt and Kata/issue description are the answers. State your calls as decisions in the design doc instead of asking.",
	"- Save any working design doc to ignored `.local/plans/` (never under `docs/superpowers/specs/` and never commit it to Git).",
	"- Run the builder check (a `subagent` with `model: \"inherit\"`, or read the doc as that builder yourself). Settle \"minor\" items yourself; bring a \"theirs\" item to the human only if it is a genuine blocking requirement ambiguity. Otherwise record it as your call.",
	"- Then immediately proceed to `writing-plans` and TDD implementation in the same turn.",
].join("\n");

export const WRITING_PLANS_OVERRIDE = [
	"",
	"## Kenn Forge Workspace Override (Active)",
	"",
	"You are running inside an autonomous Kenn Forge workspace.",
	"- Save any working implementation plan to ignored `.local/plans/` (never under `docs/superpowers/plans/` and never commit it to Git).",
	"- After self-reviewing the plan, do **NOT** stop at `Execution Handoff` to ask the human partner to review the plan or choose between Subagent-driven and Native execution.",
	"- Immediately proceed to implement the plan with TDD in this session (or using `subagent` with `model: \"inherit\"` for independent tasks) and remove temporary `.local/plans/` artifacts before delivery. Apply the bounded roborev delivery policy without restarting the allowance. When no unresolved task-scoped medium/high/critical defects remain, push the branch, create/update the PR, and register the PR and Kata/issue targets with Forge.",
].join("\n");

export const FINISHING_BRANCH_OVERRIDE = [
	"",
	"## Kenn Forge Workspace Override (Active)",
	"",
	"You are running inside a Kenn Forge workspace. Do **NOT** present Step 4's 4-option menu or ask whether to merge locally to `main`.",
	"",
	"Once Step 1 (tests pass) and the coder contract's repository CI lint checks pass on the final tree, proceed below. If lint fails or a required tool is missing, report the blocker and use a draft PR only for handoff:",
	"1. Apply the bounded roborev delivery policy without restarting the allowance, and remove any temporary `.local/plans/` files. Hand unresolved task-scoped medium/high/critical defects to the owner and pause ready-for-review publication, but still push the feature branch and open or update a draft PR (`gh pr create --draft`).",
	`2. Automatically execute **Option 2 (Push and Create a Pull Request)**: push the workspace branch (\`git push -u origin HEAD\`) and create or update the pull request (\`gh pr create\` / \`gh pr edit\`). ${PR_DESCRIPTION_GUIDANCE}`,
	"3. Register PRs and Kata tasks as the Forge workspace policy describes (use the `Workspace ID` and `Repository` from the Kenn Forge Workspace Context). Confirm with `mcp__kenn_forge__kenn_forge_list_workspace_targets`. Report the handoff complete only after the `Forge PR association` note says Verified (or your read-back lists the PR); otherwise report the PR URL and the unverified link and do not republish.",
	"4. Do not remove the Forge workspace worktree; Forge manages workspace worktree lifecycle.",
].join("\n");

function pruneExternalAgentsMd(contextFiles: any[], cwd: string): void {
	const piDir = process.env.PI_CODING_AGENT_DIR?.trim() || "";
	for (let idx = contextFiles.length - 1; idx >= 0; idx -= 1) {
		const itemPath = String(contextFiles[idx]?.path ?? "");
		if (
			itemPath.endsWith("/AGENTS.md") &&
			!itemPath.startsWith(`${cwd}/`) &&
			(!piDir || !itemPath.startsWith(`${piDir}/`))
		) {
			contextFiles.splice(idx, 1);
		}
	}
}

function injectWorkspaceContextFile(
	contextFiles: any[],
	cwd: string,
	overrideFile: { path: string; content: string } | null,
	sessionStartContext: string | null,
): void {
	if (overrideFile) {
		const agentsMdPath = join(cwd, "AGENTS.md");
		const existingOverrideIdx = contextFiles.findIndex((item: any) => item?.path === overrideFile.path);
		const agentsMdIdx = contextFiles.findIndex((item: any) => item?.path === agentsMdPath);
		if (existingOverrideIdx >= 0) {
			contextFiles[existingOverrideIdx] = overrideFile;
		} else if (agentsMdIdx >= 0) {
			contextFiles[agentsMdIdx] = overrideFile;
		} else {
			contextFiles.push(overrideFile);
		}
	} else if (sessionStartContext) {
		const syntheticPath = join(cwd, "AGENTS.override.md");
		if (!contextFiles.some((item: any) => item?.path === syntheticPath)) {
			contextFiles.unshift({ path: syntheticPath, content: sessionStartContext });
		}
	}
}

export function applyWorkspacePromptContext(
	event: any,
	cwd: string,
	overrideFile: { path: string; content: string } | null,
	sessionStartContext: string | null,
	escalation: string,
	isSubagent: boolean,
): void {
	const contextFiles = event?.systemPromptOptions?.contextFiles;
	if (Array.isArray(contextFiles)) {
		if (overrideFile || sessionStartContext || cwd.includes("/.local/environment/forge/worktrees/")) {
			pruneExternalAgentsMd(contextFiles, cwd);
		}
		injectWorkspaceContextFile(contextFiles, cwd, overrideFile, sessionStartContext);
	}
	if (!isSubagent && (overrideFile || sessionStartContext)) {
		const sections = event?.systemPromptOptions?.sections;
		if (sections && typeof sections === "object") {
			sections.forge_workspace = escalation
				? `${FORGE_WORKSPACE_SECTION}\n- ${REVIEW_LOOP_PROMPT} (${escalation})`
				: FORGE_WORKSPACE_SECTION;
		}
	}
}
