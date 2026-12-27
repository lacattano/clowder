import { appendFileSync, mkdirSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";

import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

/** The policy `clowder agent whoami --json` returns for this pane. */
export interface ContextPolicy {
  known: boolean;
  agent: string | null;
  front_door: boolean;
  enabled: boolean;
  threshold_tokens: number;
  safe: boolean;
  reason: string;
  context_dir?: string;
}

/** One reading of the pane's context size, written for the CLI to prefer. */
export interface UsageNote {
  at: string;
  tokens: number | null;
  context_window: number | null;
  percent: number | null;
}

/** One line about a context action, for the roster and the board. */
export interface Notice {
  at: string;
  agent: string;
  action: string;
  text: string;
  before?: number | null;
  after?: number | null;
  trigger?: string;
}

export function nowIso(): string {
  return new Date().toISOString();
}

export function formatTokens(tokens: number | null | undefined): string {
  if (tokens === null || tokens === undefined) return "unknown";
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(1)}M`;
  if (tokens >= 1000) return `${Math.round(tokens / 1000)}k`;
  return String(tokens);
}

/** The same directory clowder/context.py uses. Returned policy can override it. */
export function contextDirFor(env: NodeJS.ProcessEnv = process.env): string {
  if (env.CLOWDER_CONTEXT_DIR) return env.CLOWDER_CONTEXT_DIR;
  const state = env.CLOWDER_STATE || join(homedir(), ".clowder", "state.json");
  return join(dirname(state), "context");
}

function writeJson(path: string, value: unknown): void {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, `${JSON.stringify(value, null, 2)}\n`, "utf8");
}

function sessionInfo(ctx: ExtensionContext): { file: string | null; id: string | null } {
  try {
    const file = ctx.sessionManager.getSessionFile() ?? null;
    const id = ctx.sessionManager.getSessionId() ?? null;
    return { file, id };
  } catch {
    return { file: null, id: null };
  }
}

function usagePath(dir: string, sessionId: string): string {
  return join(dir, `${sessionId}.usage.json`);
}

function compactPath(dir: string, sessionId: string): string {
  return join(dir, `${sessionId}.compact.json`);
}

export function saveUsage(ctx: ExtensionContext, dir: string): void {
  const { file, id } = sessionInfo(ctx);
  if (!id) return;
  let usage: ReturnType<ExtensionContext["getContextUsage"]>;
  try {
    usage = ctx.getContextUsage();
  } catch {
    usage = undefined;
  }
  const percent = usage?.percent;
  writeJson(usagePath(dir, id), {
    at: nowIso(),
    session_file: file,
    session_id: id,
    tokens: usage?.tokens ?? null,
    context_window: usage?.contextWindow ?? null,
    percent: percent === undefined ? null : percent,
  });
}

function saveCompact(
  ctx: ExtensionContext,
  dir: string,
  action: string,
  fields: {
    tokens_before?: number | null;
    tokens_after?: number | null;
    error?: string | null;
    trigger: string;
  },
): void {
  const { file, id } = sessionInfo(ctx);
  if (!id) return;
  writeJson(compactPath(dir, id), {
    at: nowIso(),
    session_file: file,
    session_id: id,
    action,
    tokens_before: fields.tokens_before ?? null,
    tokens_after: fields.tokens_after ?? null,
    error: fields.error ?? null,
    trigger: fields.trigger,
  });
}

export function recordNotice(dir: string, notice: Notice): void {
  try {
    mkdirSync(dir, { recursive: true });
    appendFileSync(join(dir, "notices.jsonl"), `${JSON.stringify(notice)}\n`, "utf8");
  } catch {
    // A notice is a nicety; an unwritable file must not undo the action.
  }
}

function notify(ctx: ExtensionContext, line: string, level: "info" | "warning" | "error"): void {
  try {
    if (ctx.hasUI !== false) ctx.ui.notify(line, level);
  } catch {
    // Notification is best effort; the file record still holds the line.
  }
}

/** Ask the CLI for this pane's identity and boundary policy. */
export async function readPolicy(
  pi: ExtensionAPI,
  ctx: ExtensionContext,
  env: NodeJS.ProcessEnv = process.env,
): Promise<ContextPolicy | null> {
  const bin = env.CLOWDER_BIN || "clowder";
  const args = ["agent", "whoami", "--json"];
  const pane = (env.HERDR_PANE_ID || "").trim();
  if (pane) args.push("--pane", pane);
  args.push("--settled");
  try {
    const result = await pi.exec(bin, args, { cwd: ctx.cwd, timeout: 5000 });
    if (result.killed || result.code !== 0) return null;
    const parsed = JSON.parse(result.stdout) as Partial<ContextPolicy>;
    if (typeof parsed.known !== "boolean") return null;
    if (typeof parsed.enabled !== "boolean") return null;
    if (typeof parsed.safe !== "boolean") return null;
    if (typeof parsed.threshold_tokens !== "number") return null;
    return {
      known: parsed.known,
      agent: typeof parsed.agent === "string" ? parsed.agent : null,
      front_door: parsed.front_door === true,
      enabled: parsed.enabled,
      threshold_tokens: parsed.threshold_tokens,
      safe: parsed.safe,
      reason: typeof parsed.reason === "string" ? parsed.reason : "",
      context_dir: typeof parsed.context_dir === "string" ? parsed.context_dir : undefined,
    };
  } catch {
    return null;
  }
}

/**
 * Register the cleanup hooks in every pane.
 *
 * Only `agent_settled` decides to compact: it is Pi's final idle signal, unlike
 * `agent_end`, which can still be followed by retries, auto-compaction or queued
 * prompts. The handler never resets a session; a failed compaction leaves the
 * session untouched and says so in one line.
 */
export function registerContextExtension(
  pi: ExtensionAPI,
  env: NodeJS.ProcessEnv = process.env,
): void {
  let dir = contextDirFor(env);
  let inFlight = false;

  pi.on("session_start", async (_event, ctx) => {
    try {
      saveUsage(ctx, dir);
    } catch {
      // A missing session sidecar must not disturb startup.
    }
  });

  pi.on("turn_end", async (_event, ctx) => {
    try {
      saveUsage(ctx, dir);
    } catch {
      // Best effort; the next settled reading replaces it.
    }
  });

  pi.on("session_compact", async (event, ctx) => {
    try {
      saveUsage(ctx, dir);
    } catch {
      // The result below carries the before count even if usage is unwritten.
    }
    if (inFlight) return;
    // A `/compact` run from the pane (or from `clowder agent compact`).
    saveCompact(ctx, dir, "compacted", {
      tokens_before: event?.compactionEntry?.tokensBefore ?? null,
      tokens_after: null,
      trigger: "manual",
    });
  });

  pi.on("session_compact_failed", async (event, ctx) => {
    if (inFlight) return;
    saveCompact(ctx, dir, "failed", {
      error: event?.errorMessage ?? "compaction failed",
      trigger: "manual",
    });
  });

  pi.on("agent_settled", async (event, ctx) => {
    try {
      saveUsage(ctx, dir);
    } catch {
      // The policy check below may still skip cleanly.
    }
    if (event?.aborted || inFlight) return;
    if (!ctx.isIdle() || ctx.hasPendingMessages()) return;
    const usage = ctx.getContextUsage();
    if (!usage || usage.tokens === null || usage.tokens === undefined) return;

    inFlight = true;
    let started = false;
    let attempt: { agent: string; targetDir: string; before: number } | null = null;
    try {
      const policy = await readPolicy(pi, ctx, env);
      if (!policy || !policy.known || !policy.agent) return;
      if (!policy.enabled || !policy.safe) return;
      if (usage.tokens < policy.threshold_tokens) return;
      // Re-check the live boundary after the async policy read: a queued prompt
      // or a new run means wait, not compact.
      if (!ctx.isIdle() || ctx.hasPendingMessages()) return;
      if (policy.context_dir) dir = policy.context_dir;
      const targetDir = dir;
      const agent = policy.agent;
      const before = usage.tokens;
      attempt = { agent, targetDir, before };
      ctx.compact({
        onComplete: (result) => {
          inFlight = false;
          const tokensBefore =
            typeof result?.tokensBefore === "number" ? result.tokensBefore : before;
          const tokensAfter =
            typeof result?.estimatedTokensAfter === "number"
              ? result.estimatedTokensAfter
              : null;
          try {
            saveUsage(ctx, targetDir);
          } catch {
            // Best effort.
          }
          saveCompact(ctx, targetDir, "compacted", {
            tokens_before: tokensBefore,
            tokens_after: tokensAfter,
            trigger: "auto",
          });
          const line = `Context compacted: ${formatTokens(tokensBefore)} -> ${formatTokens(tokensAfter)} tokens`;
          recordNotice(targetDir, {
            at: nowIso(),
            agent,
            action: "compacted",
            text: line,
            before: tokensBefore,
            after: tokensAfter,
            trigger: "auto",
          });
          notify(ctx, line, "info");
        },
        onError: (error) => {
          inFlight = false;
          const message = error instanceof Error ? error.message : String(error);
          saveCompact(ctx, targetDir, "failed", {
            tokens_before: before,
            tokens_after: null,
            error: message,
            trigger: "auto",
          });
          const line = `Context compaction failed; session left untouched (${message})`;
          recordNotice(targetDir, {
            at: nowIso(),
            agent,
            action: "failed",
            text: line,
            before,
            trigger: "auto",
          });
          notify(ctx, line, "error");
        },
      });
      started = true;
    } catch (error) {
      if (attempt !== null) {
        const message = error instanceof Error ? error.message : String(error);
        saveCompact(ctx, attempt.targetDir, "failed", {
          tokens_before: attempt.before,
          tokens_after: null,
          error: message,
          trigger: "auto",
        });
        const line = `Context compaction failed; session left untouched (${message})`;
        recordNotice(attempt.targetDir, {
          at: nowIso(),
          agent: attempt.agent,
          action: "failed",
          text: line,
          before: attempt.before,
          trigger: "auto",
        });
        notify(ctx, line, "error");
      }
      // A policy read failure is a safe skip; a failed start is reported above.
    } finally {
      if (!started) inFlight = false;
    }
  });
}

export default function register(pi: ExtensionAPI): void {
  registerContextExtension(pi);
}
