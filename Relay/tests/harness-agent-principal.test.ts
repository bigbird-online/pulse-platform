import { describe, expect, it, vi } from 'vitest';
import { ccPromptFromRouter, ConfigValidationError, harnessPrincipalForAgent, principalCcPrompt, validateConfig } from '../src/types.js';
import { resolveMeteringPrincipal } from '../src/index.js';

describe('operator-provisioned Harness principal', () => {
  it('uses the canonical principal for Host metering without renaming the channel alias', () => {
    const agents = [
      { id: 'tcloud-pulse', harnessAgentId: 'pulse' },
      { id: 'aki' },
    ];
    const router = { getAgents: vi.fn(() => agents) };
    expect(resolveMeteringPrincipal(router as never, 'u:tcloud-pulse')).toBe('pulse');
    expect(resolveMeteringPrincipal(router as never, 'u:aki')).toBe('aki');
    expect(resolveMeteringPrincipal(router as never, 'u:missing')).toBeUndefined();
    expect(agents[0]!.id).toBe('tcloud-pulse');
  });

  it('preserves the existing identity unless an explicit mapping is configured', () => {
    expect(harnessPrincipalForAgent({ id: 'pulse' })).toBe('pulse');
    expect(harnessPrincipalForAgent({ id: 'tcloud-pulse' })).toBe('tcloud-pulse');
    expect(harnessPrincipalForAgent({ id: 'other-pulse' })).toBe('other-pulse');
  });

  it('gives a principal the ccPrompt its aliases agree on, and none when they differ', () => {
    const agreed = [
      { id: 'pulse', ccPrompt: { gitStatus: false } },
      { id: 'tcloud-pulse', harnessAgentId: 'pulse', ccPrompt: { gitStatus: false } },
      { id: 'aki' },
    ];
    expect(principalCcPrompt(agreed, 'pulse')).toEqual({ gitStatus: false });
    expect(principalCcPrompt(agreed, 'aki')).toBeUndefined();
    expect(principalCcPrompt(agreed, 'missing')).toBeUndefined();
    expect(principalCcPrompt([{ id: 'pulse', ccPrompt: { gitStatus: false } },
      { id: 'tcloud-pulse', harnessAgentId: 'pulse' }], 'pulse')).toBeUndefined();
    expect(principalCcPrompt([{ id: 'pulse', ccPrompt: { gitStatus: false } },
      { id: 'tcloud-pulse', harnessAgentId: 'pulse', ccPrompt: { gitStatus: false, systemPrompt: 'replace' } }], 'pulse')).toBeUndefined();
  });

  it('skips Agents whose principal cannot be resolved, and the shared resolver never throws', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    const agents = [
      { id: 'pulse', ccPrompt: { gitStatus: false } },
      { id: 'other', harnessAgentId: 'other.agent', ccPrompt: { gitStatus: true } },
      { id: 'broken', harnessAgentId: 'bad.id', ccPrompt: { gitStatus: false } },
    ];
    expect(principalCcPrompt(agents, 'pulse')).toEqual({ gitStatus: false });
    expect(principalCcPrompt(agents, 'broken')).toBeUndefined();
    expect(principalCcPrompt(agents, 'bad.id')).toBeUndefined();

    // The resident Relay's resolver (index.ts passes ccPromptFromRouter(router) to the scheduler).
    const router = { getAllUsers: () => [{ userId: 'owner' }], getAgents: () => agents };
    const resident = ccPromptFromRouter(router);
    expect(resident('pulse')).toEqual({ gitStatus: false });
    expect(() => resident('broken')).not.toThrow();
    expect(resident('broken')).toBeUndefined();
    const failing = ccPromptFromRouter({ getAllUsers: () => { throw new Error('router gone'); }, getAgents: () => [] });
    expect(() => failing('pulse')).not.toThrow();
    expect(failing('pulse')).toBeUndefined();
    expect(warn).toHaveBeenCalled();
    warn.mockRestore();
  });

  it('maps authority without modifying channel identity', () => {
    const agent = { id: 'tcloud-pulse', harnessAgentId: 'pulse' };
    expect(harnessPrincipalForAgent(agent)).toBe('pulse');
    expect(agent.id).toBe('tcloud-pulse');
  });

  it.each([null, 42, '', ' pulse', 'pulse ', '../pulse', 'pulse\n', 'a'.repeat(129)])(
    'rejects an invalid explicitly configured principal %j at startup and use', (harnessAgentId) => {
      const agent = { id: 'tcloud-pulse', harnessAgentId: harnessAgentId as string, name: 'Pulse', emoji: 'P',
        workspace: '/workspace', botToken: 'test-only' };
      expect(() => harnessPrincipalForAgent(agent)).toThrow(ConfigValidationError);
      expect(() => validateConfig({ users: [{ userId: 'u', defaultAgent: agent.id, agents: [agent] }] }))
        .toThrow(ConfigValidationError);
    },
  );
});
