import { describe, expect, it } from 'vitest';
import { execFileSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { resolve } from 'node:path';
import { WORKTREE_DENIAL, preToolUseDecision } from '../runtime/cc-agent-worktree-guard.mjs';
import { ccAgentWorktreeGuardSettings, ccSdkAgentWorktreeGuardHooks } from '../src/cc-session-settings.js';

const GUARD = resolve('runtime/cc-agent-worktree-guard.mjs');
const agent = (input: Record<string, unknown>) =>
  ({ tool_name: 'Agent', tool_input: { description: 'd', prompt: 'p', ...input } });

describe('CC Agent worktree guard', () => {
  it('denies isolation "worktree" and passes every other Agent call', () => {
    expect(preToolUseDecision(agent({ isolation: 'worktree' }))).toEqual({ hookSpecificOutput: {
      hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: WORKTREE_DENIAL } });
    expect(preToolUseDecision(agent({}))).toBeUndefined();
    expect(preToolUseDecision(agent({ isolation: 'remote' }))).toBeUndefined();
    expect(preToolUseDecision(undefined)).toBeUndefined();
  });

  it('runs as a hook: JSON on stdin, a decision on stdout only when it denies', () => {
    const run = (input: string) => execFileSync(process.execPath, [GUARD], { input, encoding: 'utf8' });
    expect(JSON.parse(run(JSON.stringify(agent({ isolation: 'worktree' })))).hookSpecificOutput.permissionDecision).toBe('deny');
    expect(run(JSON.stringify(agent({ subagent_type: 'Explore' })))).toBe('');
    expect(run('not json')).toBe('');
  });

  it('registers the script as a PreToolUse hook on the Agent tool', () => {
    const settings = ccAgentWorktreeGuardSettings('/usr/bin/node') as { disableAllHooks: boolean;
      hooks: { PreToolUse: Array<{ matcher: string; hooks: Array<{ command: string; args: string[]; onFailure: string }> }> } };
    const [group] = settings.hooks.PreToolUse;
    expect(group.matcher).toBe('Agent');
    // A hook that cannot start, crashes or times out blocks the call; hooks cannot be switched off below the flag source.
    expect(group.hooks[0].onFailure).toBe('block');
    expect(settings.disableAllHooks).toBe(false);
    expect(group.hooks[0].command).toBe('/usr/bin/node');
    expect(group.hooks[0].args).toEqual([GUARD]);
    expect(existsSync(group.hooks[0].args[0])).toBe(true);
  });

  it('gives cc-sdk an in-process callback that denies when its own check throws', async () => {
    const [group] = ccSdkAgentWorktreeGuardHooks().PreToolUse;
    expect(group.matcher).toBe('Agent');
    expect(await group.hooks[0](agent({ isolation: 'worktree' }))).toEqual(preToolUseDecision(agent({ isolation: 'worktree' })));
    expect(await group.hooks[0](agent({}))).toEqual({});
    const broken = ccSdkAgentWorktreeGuardHooks(() => { throw new Error('broken'); }).PreToolUse[0].hooks[0];
    expect(await broken(agent({}))).toMatchObject({ hookSpecificOutput: { permissionDecision: 'deny' } });
  });
});
