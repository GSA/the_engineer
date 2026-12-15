import { ghArguments, ghSubcommandPath, walkCommands } from "./shell.ts";

// Merging a PR is human-controlled on every surface: the agent may run it only
// after the human confirms it in the Pi UI. Pushing main is enforced by git
// itself (the `pre-push` hook `local_env.py init-repo` installs), which sees the
// real destination, so no shell-parsing predicts it here.
export function humanOnlyPublication(command: string): "pr_merge" | null {
	for (const { program, args } of walkCommands(command)) {
		const gh = ghArguments(program, args);
		if (!gh) continue;
		const sub = ghSubcommandPath(gh);
		if (sub[0] === "pr" && sub[1] === "merge") return "pr_merge";
		if (sub[0] === "api" && gh.some((arg) => /\/pulls\/\d+\/merge$/.test(arg))) return "pr_merge";
	}
	return null;
}

// True when the call really runs `gh pr create` or `gh pr edit`, rather than
// mentioning it in text, so the PR description is reformatted only on a write.
export function writesPrDescription(command: string): boolean {
	for (const { program, args } of walkCommands(command)) {
		const gh = ghArguments(program, args);
		const sub = gh ? ghSubcommandPath(gh) : [];
		if (sub[0] === "pr" && (sub[1] === "create" || sub[1] === "edit")) return true;
	}
	return false;
}
