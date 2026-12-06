import { describe, it, expect, afterEach } from 'vitest';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { restorePersistedSessions, shouldStartScheduler, startRelay } from '../src/index.js';
import { createRouter } from '../src/router.js';
import { createStateManager } from '../src/state.js';
import { conversationLaunch } from '../src/conversation-launch.js';
import { channelConversationAgent } from '../src/channel-conversation.js';

const roots: string[] = [];
afterEach(() => { for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true }); });

describe('startRelay', () => {
  it('starts scheduler observability for Feishu and local-only deployments', () => {
    expect(shouldStartScheduler(0, 1, false)).toBe(true);
    expect(shouldStartScheduler(1, 0, false)).toBe(true);
    expect(shouldStartScheduler(0, 0, true)).toBe(true);
    expect(shouldStartScheduler(0, 0, false, true)).toBe(true);
    expect(shouldStartScheduler(0, 0, false)).toBe(false);
  });

  // [P0-005] Unit Test-028
  it('throws when relay.json path is invalid', async () => {
    await expect(startRelay({ configPath: '/nonexistent/path.json' }))
      .rejects.toThrow();
  });
});

describe('restorePersistedSessions', () => {
  function setup(agent: Record<string, unknown>) {
    const root = mkdtempSync(join(tmpdir(), 'relay-restore-'));
    roots.push(root);
    const configPath = join(root, 'relay.json');
    writeFileSync(configPath, JSON.stringify({ users: [{ userId: 'owner', defaultAgent: 'pulse', agents: [{
      id: 'pulse', workspace: root, runtime: 'pi', feishu: { appId: 'cli_app', appSecret: 'unused' }, ...agent }] }] }));
    const state = createStateManager(join(root, 'state.json'));
    state.load();
    state.updateSession('owner:pulse:feishu', { poolKey: 'owner:pulse:feishu', agentId: 'pulse', runtime: 'pi',
      sessionId: 'old-feishu-session', status: 'active', lastActivity: 1, turnCount: 3 });
    const router = createRouter(configPath);
    restorePersistedSessions(router, state);
    state.dispose();
    return { router, state, agent: router.getAgents('owner')[0]! };
  }

  it('does not hand a stale `:feishu` Session to a Feishu-only Agent\'s unscoped key', () => {
    const { state, agent } = setup({});
    expect(agent.feishu?.sessionId).toBeUndefined();
    expect(state.getSession('owner:pulse:feishu')?.sessionId).toBe('old-feishu-session');
    const launch = conversationLaunch({ poolKey: 'owner:pulse', agent: channelConversationAgent(agent, 'feishu'),
      session: state.getSession('owner:pulse'), channel: 'feishu', intent: 'inbound' });
    expect(launch.sessionId).not.toBe('old-feishu-session');
    expect(launch.resume).toBe(false);
  });

  it('keeps restoring the `:feishu` Session beside a Telegram bot', () => {
    const { agent } = setup({ botToken: 'unused' });
    expect(agent.feishu?.sessionId).toBe('old-feishu-session');
    expect(agent.sessionId).toBeUndefined();
  });
});
