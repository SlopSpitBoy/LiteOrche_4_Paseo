// Wake a waiting coordinator without passing along any message content.
import type { BashOperations, ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { AsyncLocalStorage } from "node:async_hooks";
import type { ChildProcess } from "node:child_process";
import { channel } from "node:diagnostics_channel";
import { closeSync, mkdtempSync, openSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

const key = "LITEORCHE_PI_WAKE";

type Context = { hasPendingMessages(): boolean; signal?: AbortSignal };
type Event = { streamingBehavior?: string; message?: { role: string } };
type Pi = {
    on(name: string, handler: (event: Event, ctx: Context) => void): void;
    registerTool: ExtensionAPI["registerTool"];
};

// Pi awaits a cwd check before spawning. Scope Node's child notification to
// this call so a parallel tool cannot release a still-starting silent command.
const activeCall = new AsyncLocalStorage<AbortSignal>();

// Run through Pi's local backend after all tool_call rewrites. Only the caller
// stops waiting; the same backend continues draining both output streams.
function wakeable(local: BashOperations, steering: () => boolean): BashOperations {
    return {
        async exec(command, cwd, options) {
            let dir = "", fd: number;
            try {
                dir = mkdtempSync(resolve(tmpdir(), "orche-bash-"));
                fd = openSync(join(dir, "output.log"), "wx", 0o600);
            } catch {
                if (dir) try { rmSync(dir, { recursive: true, force: true }); } catch {}
                return local.exec(command, cwd, options);
            }
            const windows = process.platform === "win32";
            const path = join(dir, "output.log");
            const log = windows ? path.replaceAll("\\", "/") : path;
            const pidFile = join(dir, "pid");
            const quoted = "'" + pidFile.replaceAll("'", "'\\''") + "'";
            let background = false, logging = true;
            const controller = new AbortController();
            let started = false;
            const children = channel("child_process");
            const observe = (message: unknown) => {
                if (activeCall.getStore() !== controller.signal) return;
                const child = (message as { process: ChildProcess }).process;
                child.once("spawn", () => { started = true; });
            };
            const abort = () => controller.abort();
            options.signal?.addEventListener("abort", abort, { once: true });
            if (options.signal?.aborted) abort();
            let poll: ReturnType<typeof setInterval> | undefined;
            const early = new Promise<{ exitCode: number }>(resolve => {
                poll = setInterval(() => {
                    if (!logging || controller.signal.aborted || !steering()) return;
                    let identity = "";
                    if (windows) {
                        if (!started) return;
                    } else {
                        let pid: string;
                        try { pid = readFileSync(pidFile, "utf8").trim(); } catch { return; }
                        if (!/^\d+$/.test(pid)) return;
                        identity = ` (PID ${pid})`;
                    }
                    clearInterval(poll);
                    options.signal?.removeEventListener("abort", abort);
                    background = true;
                    options.onData(Buffer.from(`\nCommand still running${identity}. Full output and final exit code: ${log}\n`));
                    resolve({ exitCode: 0 });
                }, 75);
            });
            function record(data: Buffer | string) {
                if (logging) try { writeFileSync(fd, data); } catch { logging = false; }
            }
            async function run() {
                try {
                    const execute = () => local.exec(windows ? command : `{ printf '%s\\n' "$$" > ${quoted}; } 2>/dev/null || :\n${command}`, cwd, {
                        ...options, signal: controller.signal,
                        onData(data) {
                            record(data);
                            if (!background) options.onData(data);
                        },
                    });
                    if (windows) children.subscribe(observe);
                    const result = await (windows ? activeCall.run(controller.signal, execute) : execute());
                    if (background) record(`\nExit code: ${result.exitCode}\n`);
                    return result;
                } catch (error) {
                    if (background) record(`\nCommand failed: ${error}\n`);
                    throw error;
                } finally {
                    clearInterval(poll);
                    options.signal?.removeEventListener("abort", abort);
                    try { closeSync(fd); } catch {}
                    if (windows) children.unsubscribe(observe);
                    try {
                        if (!background) rmSync(dir, { recursive: true, force: true });
                        else if (!windows) rmSync(pidFile, { force: true });
                    } catch {}
                }
            }
            return Promise.race([run(), early]);
        },
    };
}

export default async function (pi: Pi) {
    let directory = "", file = "";
    let timer: ReturnType<typeof setInterval> | undefined;
    let pending = 0, atBoundary = 0, written = 0, queueDeadline = 0;
    let followUps = 0;

    function shutdown() {
        clearInterval(timer);
        pending = atBoundary = queueDeadline = followUps = 0;
        try {
            if (file && process.env[key] === file) delete process.env[key];
            if (directory) rmSync(directory, { recursive: true, force: true });
        } catch {}
        directory = file = "";
    }

    function publish() {
        if (!file) return;
        try {
            const data = JSON.stringify({ pid: process.pid, pending: pending > 0 });
            writeFileSync(file + ".tmp", data, { mode: 0o600 });
            renameSync(file + ".tmp", file);
            written = Date.now();
        } catch {
            // A Windows reader can temporarily block replacement. Retry next tick.
            written = 0;
        }
    }

    function clear() {
        atBoundary = 0;
        if (pending) {
            pending = 0;
            publish();
        }
    }

    // Later input handlers can delay queueing. Once the queue is observed,
    // an empty queue means the message was delivered or taken back.
    function reconcile(ctx: Context) {
        try {
            if (ctx.signal?.aborted) clear();
            else if (ctx.hasPendingMessages()) {
                queueDeadline = 0;
                if (!pending && !followUps) {
                    // RPC messages can bypass the input event.
                    pending = 1;
                    publish();
                }
            } else if (performance.now() >= queueDeadline) {
                followUps = 0;
                clear();
            }
        } catch {
            shutdown();
        }
    }

    pi.on("session_shutdown", shutdown);
    pi.on("session_start", (_, ctx) => {
        shutdown();
        try {
            directory = mkdtempSync(resolve(tmpdir(), "orche-wake-"));
            file = join(directory, "signal");
            publish();
            process.env[key] = file;
            timer = setInterval(() => {
                reconcile(ctx);
                if (Date.now() - written >= 10000) publish();
            }, 150);
            timer.unref();
        } catch {
            shutdown();
        }
    });

    pi.on("input", event => {
        if (!file || (event.streamingBehavior !== "steer" && event.streamingBehavior !== "followUp")) return;
        queueDeadline = performance.now() + 1000;
        if (event.streamingBehavior === "followUp") {
            followUps++;
            return;
        }
        pending++;
        if (pending === 1) publish();
    });
    pi.on("tool_call", (_, ctx) => { reconcile(ctx); });
    // Discard unmatched inputs if a turn passed without a user delivery.
    pi.on("turn_end", () => { atBoundary = pending; });
    pi.on("message_start", event => {
        if (!pending) {
            if (followUps && event.message?.role === "user") followUps--;
            return;
        }
        if (event.message?.role === "user") {
            atBoundary = 0;
            if (--pending === 0) publish();
        } else if (event.message?.role === "assistant" && atBoundary) {
            pending -= atBoundary;
            atBoundary = 0;
            if (!pending) publish();
        }
    });
    pi.on("agent_end", clear);
    pi.on("agent_settled", clear);

    if (!pi.registerTool) return;
    try {
        const { createBashToolDefinition, createLocalBashOperations } = await import("@earendil-works/pi-coding-agent");
        const local = createLocalBashOperations();
        const operations = wakeable(local, () => pending > 0);
        pi.registerTool(createBashToolDefinition(process.cwd(), {
            operations: { exec: (...args) => (file ? operations : local).exec(...args) },
        }));
    } catch {
        // Older Pi versions without the local backend keep their built-in tool.
    }
}
