// Hrns's hooks for pi: the command in HRNS_HOOK (`hrns limits --hook`) runs when a turn starts and after each
// tool. What it prints reaches the agent: as a hidden message at the start, appended to the tool's result after.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

export default function (pi: ExtensionAPI) {
	const command = process.env.HRNS_HOOK;
	if (!command) return;

	async function said(): Promise<string> {
		try {
			const run = await pi.exec("/bin/sh", ["-c", `${command} </dev/null`], { timeout: 10000 });
			if (run.code !== 0 || run.killed) return "";
			const out = run.stdout.trim();
			try {
				return String(JSON.parse(out)?.hookSpecificOutput?.additionalContext ?? "").trim();
			} catch {
				return out;
			}
		} catch {
			return "";
		}
	}

	pi.on("before_agent_start", async () => {
		const text = await said();
		return text ? { message: { customType: "hrns", content: text, display: false } } : undefined;
	});

	pi.on("tool_result", async (event) => {
		const text = await said();
		return text ? { content: [...(event.content ?? []), { type: "text", text }] } : undefined;
	});
}
