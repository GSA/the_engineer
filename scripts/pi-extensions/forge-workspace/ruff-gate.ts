import { spawnSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";

import { tryExec } from "./exec.ts";
import { walkCommands } from "./shell.ts";

// A repository whose CI runs `ruff check` fails every push that ships a lint
// error, and each failed run costs tokens to fetch, read and fix. Running the
// same check before `git push` turns that into one cheap local result.
const RUFF_TIMEOUT_MS = 60_000;
const MAX_REPORT_LINES = 40;
// git options that take a separate value, so the value is not the subcommand.
const GIT_VALUE_OPTIONS = new Set(["-c", "-C", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"]);

// A scope's directory: its own `cd`, else its parent's. A scope that holds only
// another shell never runs a command, so its ancestors are resolved on demand.
function scopeDirectory(dirs: Map<string, string>, scope: string): string {
	const known = dirs.get(scope);
	if (known !== undefined) return known;
	const dir = scopeDirectory(dirs, scope.includes(".") ? scope.slice(0, scope.lastIndexOf(".")) : "");
	dirs.set(scope, dir);
	return dir;
}

/**
 * Every directory a real `git push` in the command runs against (empty when it
 * pushes nothing). Honors `git -C <dir>` and a preceding `cd <dir>`; looks
 * through wrappers and `bash -c`.
 */
export function gitPushDirectories(command: string, cwd: string): string[] {
	const found: string[] = [];
	// A `bash -c` script starts in its parent's directory; its own `cd` stays inside it.
	const dirs = new Map<string, string>([["", cwd]]);
	for (const { program, args: rest, scope } of walkCommands(command)) {
		const dir = scopeDirectory(dirs, scope);
		if (program === "cd" && rest[0] && !rest[0].startsWith("-")) {
			dirs.set(scope, resolve(dir, rest[0]));
			continue;
		}
		if (!/(^|\/)git$/.test(program)) continue;
		let target = dir;
		let i = 0;
		while (i < rest.length && rest[i].startsWith("-")) {
			if (rest[i] === "-C" && rest[i + 1]) target = resolve(target, rest[i + 1]);
			i += GIT_VALUE_OPTIONS.has(rest[i]) ? 2 : 1;
		}
		if (rest[i] === "push") found.push(target);
	}
	return found;
}

const repositoryRoot = (dir: string): string | null => tryExec("git", ["-C", dir, "rev-parse", "--show-toplevel"]) || null;

// True when the repository configures ruff, so one that never opted in is left alone.
function configuresRuff(root: string): boolean {
	if (existsSync(join(root, "ruff.toml")) || existsSync(join(root, ".ruff.toml"))) return true;
	try {
		return /^\s*\[tool\.ruff[\].]/m.test(readFileSync(join(root, "pyproject.toml"), "utf8"));
	} catch {
		return false;
	}
}

/**
 * Run `ruff check` in each repository a `git push` command pushes. Returns the
 * first failing repository's findings to show the agent, or null to let the push run: no push, no ruff
 * configuration, ruff not installed, ruff itself failing (exit 2) or opt-out.
 */
export function ruffPushFailure(command: string, cwd: string, env: NodeJS.ProcessEnv = process.env): string | null {
	if (env.ENGINEER_DISABLE_RUFF_GATE === "1") return null;
	const roots = new Set<string>();
	for (const dir of gitPushDirectories(command, cwd)) {
		const root = repositoryRoot(dir);
		if (root && configuresRuff(root)) roots.add(root);
	}
	for (const root of roots) {
		const failure = ruffFailure(root, env);
		if (failure) return failure;
	}
	return null;
}

function ruffFailure(root: string, env: NodeJS.ProcessEnv): string | null {
	// Prefer the repository's own pinned ruff over whatever is on PATH.
	const venvRuff = join(root, ".venv/bin/ruff");
	const result = spawnSync(existsSync(venvRuff) ? venvRuff : "ruff", ["check", "--no-cache"], {
		cwd: root,
		encoding: "utf8",
		env,
		timeout: RUFF_TIMEOUT_MS,
		stdio: ["ignore", "pipe", "pipe"],
	});
	if (result.error || result.status !== 1) return null;
	const lines = (result.stdout || result.stderr).trimEnd().split("\n");
	const shown = lines.slice(0, MAX_REPORT_LINES).join("\n");
	const more = lines.length > MAX_REPORT_LINES ? `\n... ${lines.length - MAX_REPORT_LINES} more line(s); run \`ruff check\` for all` : "";
	return `${shown}${more}`;
}
