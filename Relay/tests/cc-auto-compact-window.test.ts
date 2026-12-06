import { describe, expect, it, vi } from 'vitest';
import { EventEmitter } from 'node:events';
import { tmpdir } from 'node:os';
import { CC_AUTO_COMPACT_WINDOW, CC_CHILD_ENV, CC_CHILD_SETTINGS, ccSessionSettings } from '../src/cc-session-settings.js';
import { CC_LINUX_USER_PRESERVED_ENV_KEYS } from '../src/pool.js';
import { TerminalManager } from '../src/web-terminal.js';

const { ptySpawn } = vi.hoisted(() => ({ ptySpawn: vi.fn() }));
vi.mock('@homebridge/node-pty-prebuilt-multiarch', () => ({ spawn: ptySpawn }));

const CAP = { CLAUDE_CODE_AUTO_COMPACT_WINDOW: '400000' };

describe('CC auto-compact window cap', () => {
  it('caps every CC child at 400k through its env and its --settings env', () => {
    expect(CC_AUTO_COMPACT_WINDOW).toBe(400_000);
    expect(CC_CHILD_ENV).toMatchObject(CAP);
    // An Agent's own settings `env` outranks the process env; the flag layer outranks them.
    expect(CC_CHILD_SETTINGS).toEqual({ env: CAP });
    expect(ccSessionSettings().env).toEqual(CAP);
    expect(ccSessionSettings({ gitStatus: false }).env).toEqual(CAP);
    // sudo keeps it for a linuxUser tenant.
    for (const key of Object.keys(CC_CHILD_ENV)) expect(CC_LINUX_USER_PRESERVED_ENV_KEYS).toContain(key);
  });

  it('resumes a web terminal session with the cap in its env and its --settings', () => {
    vi.stubEnv('CLAUDE_BIN', '/fixture/claude');
    vi.stubEnv('CLAUDE_CODE_AUTO_COMPACT_WINDOW', '1000000');
    ptySpawn.mockReturnValue({ onData: vi.fn(), onExit: vi.fn(), kill: vi.fn(), write: vi.fn(), resize: vi.fn() });
    const terminals = new TerminalManager();
    try {
      const token = terminals.createToken({ tenantId: 't', workspace: tmpdir(), sessionId: 's',
        ccArgs: ['--model', 'claude-opus-5-5-20261101', '--settings', '{"env":{"ANTHROPIC_BASE_URL":"https://fixture"}}'],
        ccEnv: { CLAUDE_CODE_AUTO_COMPACT_WINDOW: '900000' } });
      const ws = Object.assign(new EventEmitter(), { readyState: 1, send: vi.fn(), close: vi.fn() });
      terminals.attachWebSocket(token, ws as never);
      const [, args, options] = ptySpawn.mock.calls.at(-1)! as [string, string[], { env: Record<string, string> }];
      expect(options.env).toMatchObject(CAP);
      expect(JSON.parse(args[args.lastIndexOf('--settings') + 1]))
        .toEqual({ env: { ANTHROPIC_BASE_URL: 'https://fixture', ...CAP } });
    } finally {
      terminals.cleanupAll();
      vi.unstubAllEnvs();
    }
  });
});
