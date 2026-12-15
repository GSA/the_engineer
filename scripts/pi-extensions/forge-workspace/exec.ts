import { execFileSync } from "node:child_process";

const EXEC_TIMEOUT_MS = 15000;

/** Trimmed stdout of a program, or null when it fails, is missing or times out. */
export function tryExec(program: string, args: string[], options: { cwd?: string; input?: string } = {}): string | null {
	try {
		return execFileSync(program, args, {
			...options,
			encoding: "utf8",
			timeout: EXEC_TIMEOUT_MS,
			stdio: ["pipe", "pipe", "ignore"],
		}).trim();
	} catch {
		return null;
	}
}
