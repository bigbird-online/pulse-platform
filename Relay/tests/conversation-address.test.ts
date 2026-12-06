import { describe, expect, it } from 'vitest';
import { conversationAddressChannel, conversationAddressInUse, formatConversationPoolKey, parseConversationPoolKey } from '../src/conversation-address.js';

describe('persisted conversation pool keys', () => {
  it.each([
    [{ userId: 'eric', agentId: 'pulse' }, 'eric:pulse'],
    [{ userId: 'owner', agentId: 'pulse', channelScope: 'feishu' }, 'owner:pulse:feishu'],
  ] as const)('keeps the legacy bytes and round-trips %s', (address, key) => {
    expect(formatConversationPoolKey(address)).toBe(key);
    expect(parseConversationPoolKey(key)).toEqual(address);
  });

  it.each(['', 'eric', ':pulse', 'eric:', 'eric:pulse:tg', 'eric:pulse:feishu:extra'])
    ('does not guess the identity of malformed key %s', (key) => {
      expect(parseConversationPoolKey(key)).toBeUndefined();
    });

  it.each([
    { userId: '', agentId: 'pulse' },
    { userId: 'eric', agentId: '' },
  ])('rejects an empty address before persistence', address => {
    expect(() => formatConversationPoolKey(address)).toThrow(TypeError);
  });

  it('preserves legacy separator bytes without guessing their parsed identity', () => {
    const key = formatConversationPoolKey({ userId: 'eric', agentId: 'a:b' });
    expect(key).toBe('eric:a:b');
    expect(parseConversationPoolKey(key)).toBeUndefined();
  });

  it.each([
    ['feishu-only unscoped', {}, undefined, 'feishu', true],
    ['feishu-only stale suffix', {}, 'feishu', 'feishu', false],
    ['dual-channel unscoped', { botToken: 't' }, undefined, 'telegram', true],
    ['dual-channel suffix', { botToken: 't' }, 'feishu', 'feishu', true],
  ] as const)('resolves the %s address to its channel and consumer', (_name, agent, channelScope, channel, inUse) => {
    const address = { userId: 'owner', agentId: 'pulse', ...(channelScope ? { channelScope } : {}) };
    expect(conversationAddressChannel(address, agent)).toBe(channel);
    expect(conversationAddressInUse(address, agent)).toBe(inUse);
  });
});
