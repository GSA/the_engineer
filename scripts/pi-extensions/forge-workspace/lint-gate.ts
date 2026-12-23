import { spawnSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";

import { tryExec } from "./exec.ts";
import { walkCommands } from "./shell.ts";

// Run repository lint locally before publication instead of discovering failures in CI.
const LINT_TIMEOUT_MS = 120_000;
const LINT_CONFIG = ".engineer-lint.json";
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

type LintCommand = [string, ...string[]];

function lintCommands(root: string): LintCommand[] {
	const config = join(root, LINT_CONFIG);
	if (existsSync(config)) {
		const value = JSON.parse(readFileSync(config, "utf8"));
		if (!Array.isArray(value?.commands) || value.commands.length === 0 ||
			!value.commands.every((cmd: unknown) => Array.isArray(cmd) && cmd.length > 0 &&
				cmd.every((arg: unknown) => typeof arg === "string") && cmd[0].trim())) {
			throw new Error(`${LINT_CONFIG} must contain a nonempty commands array of command/argument arrays`);
		}
		return value.commands;
	}
	const commands: LintCommand[] = [];
	if (configuresRuff(root)) {
		const ruff = join(root, ".venv/bin/ruff");
		commands.push([existsSync(ruff) ? ruff : "ruff", "check", "--no-cache"]);
	}
	if (existsSync(join(root, "go.mod"))) {
		const configured = [".golangci.yml", ".golangci.yaml", ".golangci.toml", ".golangci.json"]
			.some((file) => existsSync(join(root, file)));
		commands.push(configured ? ["golangci-lint", "run", "./..."] : ["golint", "-set_exit_status", "./..."]);
	}
	const packagePath = join(root, "package.json");
	if (existsSync(packagePath)) {
		const pkg = JSON.parse(readFileSync(packagePath, "utf8"));
		if (typeof pkg.scripts?.lint === "string" && pkg.scripts.lint.trim()) {
			const manager = typeof pkg.packageManager === "string" ? pkg.packageManager.split("@")[0] :
				existsSync(join(root, "pnpm-lock.yaml")) ? "pnpm" :
				existsSync(join(root, "yarn.lock")) ? "yarn" :
				["bun.lock", "bun.lockb"].some((file) => existsSync(join(root, file))) ? "bun" : "npm";
			if (!["npm", "pnpm", "yarn", "bun"].includes(manager)) throw new Error("Unsupported package manager; configure " + LINT_CONFIG);
			commands.push([manager, "run", "lint"]);
		}
	}
	return commands;
}

/** Check every pushed repository. A configured check must succeed, including tool startup. */
export function lintPushFailure(command: string, cwd: string, env: NodeJS.ProcessEnv = process.env): string | null {
	if (env.ENGINEER_DISABLE_LINT_GATE === "1") return null;
	const roots = new Set<string>();
	for (const dir of gitPushDirectories(command, cwd)) {
		const root = repositoryRoot(dir);
		if (root) roots.add(root);
	}
	for (const root of roots) {
		let commands: LintCommand[];
		try { commands = lintCommands(root); }
		catch (error) { return `${root}: cannot load lint checks: ${String(error)}`; }
		for (const [program, ...args] of commands) {
			const result = spawnSync(program, args, {
				cwd: root, encoding: "utf8", env, timeout: LINT_TIMEOUT_MS,
				maxBuffer: 1024 * 1024, stdio: ["ignore", "pipe", "pipe"],
			});
			if (!result.error && result.status === 0) continue;
			const label = [program, ...args].join(" ");
			const lines = [result.stdout, result.stderr, result.error?.message].filter(Boolean).join("\n").trimEnd().split("\n");
			const shown = lines.slice(0, MAX_REPORT_LINES).join("\n").slice(0, 8000);
			return `${root}: \`${label}\` failed (${result.signal || result.status || "tool error"}).\n${shown}\nRerun \`${label}\` locally for full output.`;
		}
	}
	return null;
}
