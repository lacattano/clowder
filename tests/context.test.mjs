// Run: node tests/context.test.mjs <installed-pi-package-directory>
// The package directory is where jiti resolves, normally the global
// @earendil-works/pi-coding-agent install.
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const repo = resolve(here, '..');
const root = resolve(process.argv[2]);
const requirePi = createRequire(join(root, 'package.json'));
const { createJiti } = requirePi('jiti');
const jiti = createJiti(import.meta.url);
const { registerContextExtension, contextDirFor, formatTokens } = await jiti.import(
  resolve(repo, 'extensions/context.ts'),
);

const work = mkdtempSync(join(tmpdir(), 'clowder-context-'));
try {
  const dir = join(work, 'context');
  const sessionFile = join(work, 'session.jsonl');
  const env = { CLOWDER_CONTEXT_DIR: dir, HERDR_PANE_ID: 'w9:p1' };
  assert.equal(contextDirFor(env), dir);
  assert.equal(formatTokens(320000), '320k');
  assert.equal(formatTokens(null), 'unknown');

  function makePi(policy, calls) {
    const handlers = new Map();
    return {
      handlers,
      on(event, handler) {
        handlers.set(event, handler);
        return () => {};
      },
      async exec(command, args, options) {
        calls.push({ command, args, options });
        return { stdout: JSON.stringify(policy), stderr: '', code: 0, killed: false };
      },
    };
  }

  function makeCtx(usage, flags = {}) {
    const compacted = [];
    const notifications = [];
    return {
      compacted,
      notifications,
      cwd: work,
      hasUI: true,
      ui: { notify: (line, level) => notifications.push({ line, level }) },
      sessionManager: {
        getSessionFile: () => sessionFile,
        getSessionId: () => 'sess-0001',
      },
      getContextUsage: () => usage,
      isIdle: () => flags.idle ?? true,
      hasPendingMessages: () => flags.pending ?? false,
      compact: (options) => compacted.push(options),
    };
  }

  const policy = {
    known: true,
    agent: 'topcat',
    front_door: true,
    enabled: true,
    threshold_tokens: 250000,
    safe: true,
    reason: '',
    context_dir: dir,
  };

  // Under the threshold, busy, queued or unsafe never triggers compaction.
  for (const [label, usage, flags, currentPolicy] of [
    ['small', { tokens: 1000, contextWindow: 1000000, percent: 0.1 }, {}, policy],
    ['unknown', { tokens: null, contextWindow: 1000000, percent: null }, {}, policy],
    ['busy', { tokens: 300000, contextWindow: 1000000, percent: 30 }, { idle: false }, policy],
    ['queued', { tokens: 300000, contextWindow: 1000000, percent: 30 }, { pending: true }, policy],
    ['unsafe', { tokens: 300000, contextWindow: 1000000, percent: 30 }, {}, { ...policy, safe: false }],
    ['disabled', { tokens: 300000, contextWindow: 1000000, percent: 30 }, {}, { ...policy, enabled: false }],
    ['unknown-pane', { tokens: 300000, contextWindow: 1000000, percent: 30 }, {}, { ...policy, known: false }],
  ]) {
    const calls = [];
    const pi = makePi(currentPolicy, calls);
    registerContextExtension(pi, env);
    const ctx = makeCtx(usage, flags);
    await pi.handlers.get('agent_settled')({ type: 'agent_settled', aborted: false }, ctx);
    assert.equal(ctx.compacted.length, 0, `${label} must not compact`);
  }

  // Aborted runs do not compact either.
  {
    const calls = [];
    const pi = makePi(policy, calls);
    registerContextExtension(pi, env);
    const ctx = makeCtx({ tokens: 300000, contextWindow: 1000000, percent: 30 });
    await pi.handlers.get('agent_settled')({ type: 'agent_settled', aborted: true }, ctx);
    assert.equal(ctx.compacted.length, 0);
  }

  // Front door over the threshold compacts quietly after a settled run.
  {
    const calls = [];
    const pi = makePi(policy, calls);
    registerContextExtension(pi, env);
    const ctx = makeCtx({ tokens: 310000, contextWindow: 1000000, percent: 31 });
    await pi.handlers.get('agent_settled')({ type: 'agent_settled', aborted: false }, ctx);
    assert.equal(ctx.compacted.length, 1);
    assert.equal(ctx.notifications.length, 0, 'no notification before completion');
    assert.ok(calls[0].args.includes('--pane'));
    assert.ok(calls[0].args.includes('w9:p1'));
    assert.ok(calls[0].args.includes('--settled'));
    ctx.compacted[0].onComplete({ tokensBefore: 310000, estimatedTokensAfter: 42000 });
    assert.equal(ctx.notifications.length, 1);
    assert.equal(ctx.notifications[0].level, 'info');
    assert.match(ctx.notifications[0].line, /^Context compacted: 310k -> 42k tokens$/);

    const result = JSON.parse(readFileSync(join(dir, 'sess-0001.compact.json'), 'utf8'));
    assert.equal(result.action, 'compacted');
    assert.equal(result.tokens_before, 310000);
    assert.equal(result.tokens_after, 42000);
    assert.equal(result.trigger, 'auto');
    const notices = readFileSync(join(dir, 'notices.jsonl'), 'utf8').trim().split('\n');
    const latest = JSON.parse(notices.at(-1));
    assert.equal(latest.agent, 'topcat');
    assert.equal(latest.action, 'compacted');
    assert.match(latest.text, /context compacted/i);
  }

  // A failed compaction leaves the session untouched, records it and notifies.
  {
    const calls = [];
    const pi = makePi(policy, calls);
    registerContextExtension(pi, env);
    const ctx = makeCtx({ tokens: 310000, contextWindow: 1000000, percent: 31 });
    await pi.handlers.get('agent_settled')({ type: 'agent_settled', aborted: false }, ctx);
    assert.equal(ctx.compacted.length, 1);
    ctx.compacted[0].onError(new Error('provider down'));
    const result = JSON.parse(readFileSync(join(dir, 'sess-0001.compact.json'), 'utf8'));
    assert.equal(result.action, 'failed');
    assert.equal(result.error, 'provider down');
    assert.equal(ctx.notifications.length, 1);
    assert.equal(ctx.notifications[0].level, 'error');
    assert.match(ctx.notifications[0].line, /session left untouched/);
    const notices = readFileSync(join(dir, 'notices.jsonl'), 'utf8').trim().split('\n');
    assert.match(JSON.parse(notices.at(-1)).text, /left untouched/);
  }

  // A built-in /compact or /compact failure writes the result file for the CLI.
  {
    const calls = [];
    const pi = makePi(policy, calls);
    registerContextExtension(pi, env);
    const ctx = makeCtx({ tokens: null, contextWindow: 1000000, percent: null });
    await pi.handlers.get('session_compact')(
      { type: 'session_compact', compactionEntry: { tokensBefore: 300000 }, reason: 'manual' },
      ctx,
    );
    let result = JSON.parse(readFileSync(join(dir, 'sess-0001.compact.json'), 'utf8'));
    assert.equal(result.action, 'compacted');
    assert.equal(result.tokens_before, 300000);
    await pi.handlers.get('session_compact_failed')(
      { type: 'session_compact_failed', errorMessage: 'nothing to compact' },
      ctx,
    );
    result = JSON.parse(readFileSync(join(dir, 'sess-0001.compact.json'), 'utf8'));
    assert.equal(result.action, 'failed');
    assert.equal(result.error, 'nothing to compact');
    assert.equal(ctx.compacted.length, 0);
  }
  assert.ok(existsSync(sessionFile === '' ? '' : work));
  console.log('context extension: all checks passed');
} finally {
  rmSync(work, { recursive: true, force: true });
}
