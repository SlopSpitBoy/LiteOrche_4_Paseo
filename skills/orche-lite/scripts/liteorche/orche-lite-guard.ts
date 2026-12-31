// Session-local guard. Tool calls never start an external process.
const KEY = "orche-lite-guard";
const BLOCKED = new Set(["subagent", "spawn_agent", "Agent", "Task", "Explore", "swarm", "run_workflow"]);

type Event = { reason?: string; source?: string; text?: string; toolName?: string };
type Entry = { customType?: string; data?: { active?: boolean } };
type Context = { sessionManager?: { getBranch?(): Entry[] } };
type Pi = {
    on(name: string, handler: (event: Event, ctx: Context) => unknown): void;
    appendEntry?(key: string, data: { active: boolean }): void;
};

export function classifyPrompt(text: unknown) {
    if (typeof text !== "string") return "none";
    const match = /^(?:\/orche-lite|\$orche-lite|\/skill:orche-lite)(?=\s|$)/.exec(text.trim());
    if (!match) return "none";
    const rest = text.trim().slice(match[0].length).trim().toLowerCase();
    if (rest === "--off") return "deactivate";
    if (rest === "help" || rest === "도움말") return "noop";
    return "activate";
}

export default function guard(pi: Pi) {
    let active = false;

    function save(value: boolean) {
        active = value;
        try {
            pi.appendEntry?.(KEY, { active });
        } catch {
            // Read-only sessions still have the in-memory guard.
        }
    }

    function restore(event: Event, ctx: Context) {
        active = false;
        if (event?.reason === "new") return;
        try {
            const branch = ctx.sessionManager?.getBranch?.() ?? [];
            for (let i = branch.length - 1; i >= 0; i--) {
                const entry = branch[i];
                if (entry.customType === KEY && typeof entry.data?.active === "boolean") {
                    active = entry.data.active;
                    break;
                }
            }
        } catch {
            // Do not carry another session's state into an unreadable branch.
        }
    }

    pi.on("session_start", restore);
    pi.on("session_switch", restore);
    pi.on("session_fork", () => save(false));
    pi.on("input", (event) => {
        if (event.source === "extension") return;
        const action = classifyPrompt(event.text);
        if (action === "activate" || action === "deactivate") save(action === "activate");
    });
    pi.on("tool_call", (event) => {
        if (!event.toolName || !BLOCKED.has(event.toolName)) return;
        if (process.env.LITEORCHE_WORKER === "1") {
            return { block: true, reason: "An orche worker cannot start nested agents. Return to the coordinator." };
        }
        if (active) {
            return { block: true, reason: "/orche-lite is active. Use orche workers or send /orche-lite --off to disable the guard in this session." };
        }
    });
}
