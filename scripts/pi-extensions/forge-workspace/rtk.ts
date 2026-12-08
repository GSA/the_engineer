import { spawnSync } from "node:child_process";

import { createsPr } from "./pr-evidence.ts";
import { humanOnlyPublication, writesPrDescription } from "./publication-guard.ts";
import { roborevInvocations } from "./roborev-budget.ts";

// RTK ("rtk-oss", Apache-2.0) rewrites noisy developer commands such as
// `git status` to `rtk git status`, which prints a compact form with the same
// exit code. `rtk rewrite -- <command>` is the single source of truth: exit 0
// or 3 prints a rewrite (3 defers approval to the host, which Pi's own gates
// handle), exit 1 means nothing to rewrite and exit 2 means a deny.
const REWRITE_TIMEOUT_MS = 2000;

/**
 * The RTK form of a bash command, or null to run it unchanged. Callers run the
 * publication and review-budget gates on the original command first; this
 * function only produces the final command string.
 */
export function rtkRewrite(command: string, env: NodeJS.ProcessEnv = process.env): string | null {
	// Only a configured Engineer profile compresses: telemetry off and a private
	// history database, so RTK never writes outside the isolated state.
	if (env.ENGINEER_DISABLE_RTK === "1") return null;
	if (env.RTK_TELEMETRY_DISABLED !== "1" || !env.RTK_DB_PATH) return null;
	// Commands that publish keep their text: the PR-summary, PR-evidence and
	// roborev result hooks match on the command the agent wrote.
	if (writesPrDescription(command) || createsPr(command) || roborevInvocations(command).length) return null;
	let result;
	try {
		result = spawnSync("rtk", ["rewrite", "--", command], {
			encoding: "utf8",
			env,
			timeout: REWRITE_TIMEOUT_MS,
			stdio: ["ignore", "pipe", "ignore"],
		});
	} catch {
		return null;
	}
	if (result.error || (result.status !== 0 && result.status !== 3)) return null;
	const rewritten = (result.stdout ?? "").replace(/\n$/, "");
	if (!rewritten || rewritten === command) return null;
	// A rewrite never introduces a gated command.
	if (humanOnlyPublication(rewritten) || roborevInvocations(rewritten).length) return null;
	return rewritten;
}
