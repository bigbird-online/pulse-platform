import { afterAll, describe, expect, it } from 'vitest';
import { execFileSync, spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { chmodSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import {
  AGENT_TOOL, DECLARE_TOOL, WORK_ITEM_TOOL, guardedOperation, mainTranscriptPath, markedDispatch, preToolUseDecision,
  requestDeclarationState, sessionDeclaration, trustedTranscriptPath,
} from '../runtime/cc-session-wi-guard.mjs';
import { currentPath, sessionCurrentWi, wiEvidenceRoot } from '../runtime/session-wi-current.mjs';
import { canonicalPython } from './helpers/canonical-python.js';
import { piGuardedOperation } from '../runtime/pi-work-item-core.mjs';
import {
  EVIDENCE_MATCHER, GUARD_MATCHER, NAMED_REQUEST_WI, SESSION_WI_REMINDER, addCcHostHookSettings, codexSessionDeclared, namingRequestWi,
  withSessionWiReminder,
} from '../src/session-wi-guard.js';

const GUARD = resolve('runtime/cc-session-wi-guard.mjs');
const ACK = (wi: string) => JSON.stringify({ origin: 'agent_declaration', schema: 'cc_request_wi/v1', wi });

const request = (promptId: string, text = '做事') =>
  ({ type: 'user', isSidechain: false, promptId, message: { role: 'user', content: text } });
const declareUse = (id: string, wi = 'wi_20261015_422') =>
  ({ type: 'assistant', isSidechain: false, message: { content: [{ type: 'tool_use', id, name: DECLARE_TOOL, input: { wi } }] } });
const declareResult = (id: string, promptId: string, wi = 'wi_20261015_422', extra: Record<string, unknown> = {}) =>
  ({ type: 'user', isSidechain: false, promptId,
    message: { content: [{ type: 'tool_result', tool_use_id: id, content: ACK(wi), ...extra }] } });
const transcript = (...rows: unknown[]) => rows.map(row => JSON.stringify(row)).join('\n') + '\n';
const bash = (command: string) => ({ tool_name: 'Bash', tool_input: { command } });

describe('CC request declaration state', () => {
  it('follows the latest human request and its own declaration', () => {
    expect(requestDeclarationState(transcript(request('p1')))).toBe('undeclared');
    expect(requestDeclarationState(transcript(request('p1'), declareUse('u1'), declareResult('u1', 'p1')))).toBe('declared');
    expect(requestDeclarationState(transcript(request('p1'), declareUse('u1'), declareResult('u1', 'p1'), request('p2'))))
      .toBe('undeclared');
    expect(requestDeclarationState('')).toBe('unknown');
  });

  it('does not count refused, foreign-prompt or subagent declarations', () => {
    expect(requestDeclarationState(transcript(request('p1'), declareUse('u1'),
      declareResult('u1', 'p1', 'wi_20261015_422', { is_error: true })))).toBe('undeclared');
    expect(requestDeclarationState(transcript(request('p1'), declareUse('u1'), declareResult('u1', 'p0')))).toBe('undeclared');
    expect(requestDeclarationState(transcript(request('p1'), { ...declareUse('u1'), isSidechain: true },
      { ...declareResult('u1', 'p1'), isSidechain: true }))).toBe('undeclared');
  });

  it('keeps the request across interrupts and task notifications', () => {
    const declared = [request('p1'), declareUse('u1'), declareResult('u1', 'p1')];
    expect(requestDeclarationState(transcript(...declared, request('p1', '[Request interrupted by user]')))).toBe('declared');
    expect(requestDeclarationState(transcript(...declared,
      { ...request('p9', '<task-notification><task-id>x</task-id></task-notification>') }))).toBe('declared');
  });
});

describe('CC write-operation guard', () => {
  const SID = '4f0c2a8e-1b2c-4d3e-8f90-123456789abc';
  // A CC home as the hook inherits it: the session's transcript sits one project directory below projects/.
  const HOME = mkdtempSync(join(tmpdir(), 'cc-home-'));
  const PROJECT = join(HOME, '.claude', 'projects', '-repo');
  mkdirSync(PROJECT, { recursive: true });
  const TRANSCRIPT = join(PROJECT, `${SID}.jsonl`);
  afterAll(() => rmSync(HOME, { recursive: true, force: true }));
  // `current`: the WI (or none) the main chain last declared; undefined when it never did. `body` replaces the whole transcript.
  const decide = (input: object, current: string | undefined, body?: string) => {
    writeFileSync(TRANSCRIPT, body ?? (current
      ? transcript(request('p1'), declareUse('u1', current), declareResult('u1', 'p1', current))
      : transcript(request('p1'))));
    return preToolUseDecision({ session_id: SID, transcript_path: TRANSCRIPT, ...input }, undefined, { HOME });
  };

  it.each([
    'git commit -m "fix: x"', 'git -C /repo push origin HEAD', 'cd /repo && git push', 'bash -c "cd x && git push"',
    'gh pr merge 12 --squash', '/py -I -B Scripts/pulse-gh.py --transport local run -- pr merge 12',
    'launchctl bootout gui/501/com.x', 'sudo launchctl bootstrap gui/501 /p.plist', 'FOO=1 git commit -am x',
  ])('denies %s until the session declares a WI, then lets every later request through', (command) => {
    const denied = decide(bash(command), undefined);
    expect(denied?.hookSpecificOutput.permissionDecision).toBe('deny');
    expect(denied?.hookSpecificOutput.permissionDecisionReason).toContain(DECLARE_TOOL);
    expect(denied?.hookSpecificOutput.permissionDecisionReason).toContain('本会话尚未声明 WI');
    // The declaration carries over: a later, undeclared request still writes.
    expect(decide(bash(command), undefined, transcript(request('p1'), declareUse('u1'), declareResult('u1', 'p1'), request('p2'))))
      .toBeUndefined();
  });

  it('keeps a session declared none read-only until it declares a WI', () => {
    const denied = decide(bash('git push'), 'none');
    expect(denied?.hookSpecificOutput.permissionDecision).toBe('deny');
    expect(denied?.hookSpecificOutput.permissionDecisionReason).toContain('本会话当前声明为 none');
    expect(decide(bash('git status'), 'none')).toBeUndefined();
    expect(decide(bash('git push'), 'wi_20261015_422')).toBeUndefined();
  });

  it.each(['git status', 'git log --grep push', 'echo "git push"', 'gh pr view 12', 'launchctl print gui/501', 'ls'])(
    'lets read-only %s through undeclared', (command) => {
      expect(decide(bash(command), undefined)).toBeUndefined();
    });

  it('guards only the work-item execute action and never the declaration itself', () => {
    expect(decide({ tool_name: WORK_ITEM_TOOL, tool_input: { action: 'execute' } }, undefined)).toBeDefined();
    expect(decide({ tool_name: WORK_ITEM_TOOL, tool_input: { action: 'inspect' } }, undefined)).toBeUndefined();
    expect(decide({ tool_name: DECLARE_TOOL, tool_input: { wi: 'wi_20261015_422' } }, undefined)).toBeUndefined();
    expect(guardedOperation('Read', { file_path: '/x' })).toBeUndefined();
    expect(GUARD_MATCHER.split('|')).toEqual(['Bash', WORK_ITEM_TOOL, AGENT_TOOL]);
  });

  it.each(['create_draft', 'create_lightweight'])('lets %s create the WI the request then declares', (intent) => {
    expect(decide({ tool_name: WORK_ITEM_TOOL, tool_input: { action: 'execute', intent } }, undefined)).toBeUndefined();
    expect(decide({ tool_name: WORK_ITEM_TOOL, tool_input: { action: 'execute', intent: 'start_work' } }, undefined))
      .toBeDefined();
    expect(piGuardedOperation('pulse_work_item', { action: 'execute', intent })).toBeUndefined();
    expect(piGuardedOperation('pulse_work_item', { action: 'execute', intent: 'start_work' })).toBe('pulse_work_item execute');
  });

  it('lets continue_here claim its WI beside the request\'s own declaration', () => {
    const input = { tool_name: WORK_ITEM_TOOL, tool_input: { action: 'execute', intent: 'continue_here' } };
    expect(decide(input, undefined)).toBeUndefined();
    expect(piGuardedOperation('pulse_work_item', input.tool_input)).toBeUndefined();
  });

  it('judges a write by the latest successful main-chain declaration in the session transcript', () => {
    const switched = [request('p1'), declareUse('u1'), declareResult('u1', 'p1'), request('p2'),
      declareUse('u2', 'none'), declareResult('u2', 'p2', 'none')];
    expect(sessionDeclaration(transcript(...switched))).toBe('none');
    expect(decide(bash('git push'), undefined, transcript(...switched))?.hookSpecificOutput.permissionDecisionReason)
      .toContain('本会话当前声明为 none');
    // A refused call, a sidechain (sub-agent) declaration or a mismatched ack never moves it.
    const kept = transcript(request('p1'), declareUse('u1'), declareResult('u1', 'p1'),
      declareUse('u2', 'none'), declareResult('u2', 'p1', 'none', { is_error: true }),
      { ...declareUse('u3', 'none'), isSidechain: true }, { ...declareResult('u3', 'p1', 'none'), isSidechain: true },
      declareUse('u4', 'none'), declareResult('u4', 'p1', 'wi_20261201_007'));
    expect(sessionDeclaration(kept)).toBe('wi_20261015_422');
    expect(decide(bash('git push'), undefined, kept)).toBeUndefined();
    expect(sessionDeclaration(transcript(request('p1'), { ...declareUse('u1'), isSidechain: true },
      { ...declareResult('u1', 'p1'), isSidechain: true }))).toBeUndefined();
  });

  it('denies with a retry hint when the session transcript is not a trusted, readable record', () => {
    const unreadable = (input: object, env: Record<string, string | undefined> = { HOME },
      read?: (path: string) => string) => {
      writeFileSync(TRANSCRIPT, transcript(request('p1'), declareUse('u1'), declareResult('u1', 'p1')));
      const decision = preToolUseDecision({ ...bash('git push'), ...input }, read, env);
      expect(decision?.hookSpecificOutput.permissionDecision).toBe('deny');
      expect(decision?.hookSpecificOutput.permissionDecisionReason).toContain('稍后重试');
    };
    expect(trustedTranscriptPath({ session_id: SID, transcript_path: TRANSCRIPT }, { HOME })).toBe(TRANSCRIPT);
    // A sub-agent's own transcript maps to its main session's.
    expect(trustedTranscriptPath({ session_id: SID, transcript_path: join(PROJECT, SID, 'subagents', 'agent-1.jsonl') }, { HOME }))
      .toBe(TRANSCRIPT);
    for (const session_id of ['cc-session', `../${SID}`, '', undefined]) unreadable({ session_id, transcript_path: TRANSCRIPT });
    unreadable({ session_id: SID });
    unreadable({ session_id: SID, transcript_path: join(PROJECT, `${randomUUID()}.jsonl`) });
    unreadable({ session_id: SID, transcript_path: join(PROJECT, `${SID}.jsonl`) }, { HOME: tmpdir() });
    unreadable({ session_id: SID, transcript_path: `-repo/${SID}.jsonl` });
    unreadable({ session_id: SID, transcript_path: TRANSCRIPT }, { HOME }, () => { throw new Error('EACCES'); });
    const outside = mkdtempSync(join(tmpdir(), 'cc-outside-'));
    try {
      writeFileSync(join(outside, `${SID}.jsonl`), transcript(request('p1'), declareUse('u1'), declareResult('u1', 'p1')));
      unreadable({ session_id: SID, transcript_path: join(outside, `${SID}.jsonl`) });
      const linked = join(HOME, '.claude', 'projects', '-linked');
      mkdirSync(linked);
      symlinkSync(join(outside, `${SID}.jsonl`), join(linked, `${SID}.jsonl`));
      unreadable({ session_id: SID, transcript_path: join(linked, `${SID}.jsonl`) });
      mkdirSync(join(PROJECT, 'deep'));
      writeFileSync(join(PROJECT, 'deep', `${SID}.jsonl`), '');
      unreadable({ session_id: SID, transcript_path: join(PROJECT, 'deep', `${SID}.jsonl`) });
      // CLAUDE_CONFIG_DIR, when CC runs with one, names the projects directory instead of HOME.
      expect(trustedTranscriptPath({ session_id: SID, transcript_path: TRANSCRIPT },
        { HOME: outside, CLAUDE_CONFIG_DIR: join(HOME, '.claude') })).toBe(TRANSCRIPT);
      unreadable({ session_id: SID, transcript_path: TRANSCRIPT }, { HOME, CLAUDE_CONFIG_DIR: outside });
    } finally {
      rmSync(outside, { recursive: true, force: true });
      rmSync(join(HOME, '.claude', 'projects', '-linked'), { recursive: true, force: true });
      rmSync(join(PROJECT, 'deep'), { recursive: true, force: true });
    }
  });

  it('a sub-agent\'s write is judged by its main session\'s transcript', () => {
    // CC hands a sub-agent's hook the main session's session_id with its own agent_id.
    expect(decide({ agent_id: 'a1b2c3', ...bash('git push') }, 'wi_20261015_422')).toBeUndefined();
    expect(decide({ agent_id: 'a1b2c3', ...bash('git push') }, undefined)?.hookSpecificOutput.permissionDecision).toBe('deny');
  });

  describe('marked Agent dispatch', () => {
    const agent = (prompt: string) => ({ tool_name: AGENT_TOOL, tool_input: { description: 'x', prompt } });
    const marked = agent('[WI: wi_20261201_007]\n做子 WI 的事');
    const declaredHere = transcript(request('p1'), declareUse('u1'), declareResult('u1', 'p1'));
    const carriedOnly = transcript(request('p1'), declareUse('u1'), declareResult('u1', 'p1'), request('p2'));

    it('needs a declaration in the request itself; a carried one does not count', () => {
      const denied = decide(marked, 'wi_20261015_422', carriedOnly);
      expect(denied?.hookSpecificOutput.permissionDecision).toBe('deny');
      expect(denied?.hookSpecificOutput.permissionDecisionReason).toContain('[WI: wi_20261201_007]');
      expect(denied?.hookSpecificOutput.permissionDecisionReason).toContain('沿用的不算');
      expect(decide(marked, 'wi_20261015_422', declaredHere)).toBeUndefined();
      const none = transcript(request('p1'), declareUse('u1', 'none'), declareResult('u1', 'p1', 'none'));
      expect(decide(marked, 'none', none)?.hookSpecificOutput.permissionDecision).toBe('deny');
    });

    it('lets an unmarked dispatch, or one whose transcript cannot be read, through', () => {
      expect(decide(agent('查一下 X'), undefined, carriedOnly)).toBeUndefined();
      expect(decide(agent('先读 [WI: wi_20261201_007]'), undefined, carriedOnly)).toBeUndefined();
      expect(markedDispatch({ prompt: '[WI: wi_20261201_007] 做事' })).toBe('wi_20261201_007');
      expect(preToolUseDecision({ session_id: SID, transcript_path: '/t/s.jsonl', ...marked },
        () => { throw new Error('gone'); }, { HOME })).toBeUndefined();
      expect(decide(marked, undefined, '')).toBeUndefined();
    });
  });

  it('judges a subagent call by the main session transcript', () => {
    expect(mainTranscriptPath('/p/sid/subagents/agent-1.jsonl')).toBe('/p/sid.jsonl');
    expect(mainTranscriptPath('/p/sid.jsonl')).toBe('/p/sid.jsonl');
  });

  it('reads the pointer the ComputeCost evidence hook writes, which a sub-agent declaration never moves', () => {
    const root = mkdtempSync(join(tmpdir(), 'wi-current-'));
    try {
      const hook = resolve('../ComputeCost/runtime/cc-wi-evidence-hook.py');
      const runner = 'import importlib.util, io, sys\nspec=importlib.util.spec_from_file_location("hook", sys.argv[1]); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n'
        + 'for line in sys.stdin.read().splitlines(): m.main(io.StringIO(line), sys.argv[2])\n';
      const declare = (wi: string, call: string, agent?: string) => JSON.stringify({ session_id: SID, hook_event_name: 'PostToolUse',
        tool_name: DECLARE_TOOL, tool_input: { wi }, tool_use_id: call, duration_ms: 5, ...(agent ? { agent_id: agent } : {}),
        tool_response: [{ type: 'text', text: ACK(wi) }] });
      const write = (...lines: string[]) => {
        const run = spawnSync(canonicalPython, ['-c', runner, hook, root], { input: lines.join('\n'), encoding: 'utf8',
          env: { PATH: process.env['PATH'] ?? '' } });
        expect(run.status, run.stderr).toBe(0);
      };
      expect(sessionCurrentWi(SID, root)).toBeUndefined();
      write(declare('wi_20261015_422', 'toolu_1'));
      expect(sessionCurrentWi(SID, root)).toBe('wi_20261015_422');
      write(declare('wi_20261201_007', 'toolu_2', 'a1b2c3'));
      expect(sessionCurrentWi(SID, root)).toBe('wi_20261015_422');
      write(declare('none', 'toolu_3'));
      expect(sessionCurrentWi(SID, root)).toBe('none');
      // A pointer that is not this session's, or not a declaration, reads as none at all.
      writeFileSync(currentPath(SID, root)!, JSON.stringify({ schema: 'pulse_wi_current/v1', session_id: 'other', wi: 'none' }));
      expect(sessionCurrentWi(SID, root)).toBeUndefined();
    } finally { rmSync(root, { recursive: true, force: true }); }
  }, 20000);

  it('resolves the same root as ComputeCost, from the account and not from HOME', () => {
    const python = spawnSync(canonicalPython, ['-I', '-c', 'import sys; sys.path.insert(0, sys.argv[1]); '
      + 'from pulse_compute_cost import wi_evidence; print(wi_evidence.default_root())', resolve('../ComputeCost')],
    { encoding: 'utf8', env: { HOME: tmpdir(), PATH: process.env['PATH'] ?? '' } });
    expect(python.status, python.stderr).toBe(0);
    const node = execFileSync(process.execPath, ['--input-type=module', '-e',
      `import { wiEvidenceRoot } from ${JSON.stringify(resolve('runtime/session-wi-current.mjs'))}; console.log(wiEvidenceRoot())`],
    { encoding: 'utf8', env: { HOME: tmpdir(), PATH: process.env['PATH'] ?? '' } });
    expect(node.trim()).toBe(python.stdout.trim());
    expect(node.trim()).toBe(wiEvidenceRoot());
  }, 20000);

  it('judges writes by the latest declaration when the pointer is stale: read-only directory, failed lock, months out of order', () => {
    const root = mkdtempSync(join(tmpdir(), 'wi-current-'));
    const pointerDir = join(root, 'current', 'cc');
    // Drives ComputeCost's real writer; `mode` injects the failure around the second (latest) declaration.
    const runner = 'import io, json, sys\nfrom unittest.mock import patch\nsys.path.insert(0, sys.argv[1])\n'
      + 'from pulse_compute_cost import wi_evidence as w\nroot, sid, mode = sys.argv[2], sys.argv[3], sys.argv[4]\n'
      + 'row = lambda wi, call, at: w.record(runtime="cc", session_id=sid, agent_id="", call_id=call, tool="declare", wi=wi, started_at=at, ended_at=at, ok=True)\n'
      + 'first, latest = (row("wi_20261015_422", "toolu_1", "2026-12-02T01:00:00.000000Z"), row("none", "toolu_2", "2026-12-02T02:00:00.000000Z"))\n'
      + 'if mode == "months": first, latest = row("none", "toolu_2", "2027-01-01T00:00:01.000000Z"), row("wi_20261015_422", "toolu_1", "2026-12-31T23:59:59.000000Z")\n'
      + 'assert w.append(first, root)\n'
      + 'if mode == "seed": sys.exit(0)\n'
      + 'if mode == "flock":\n    with patch.object(w.fcntl, "flock", side_effect=[None, OSError("injected")]): assert w.append(latest, root)\n'
      + 'else: assert w.append(latest, root)\n';
    const run = (mode: string, before?: () => void) => {
      rmSync(root, { recursive: true, force: true });
      mkdirSync(pointerDir, { recursive: true });
      if (before) before();
      const result = spawnSync(canonicalPython, ['-I', '-c', runner, resolve('../ComputeCost'), root, SID, mode],
        { encoding: 'utf8', env: { PATH: process.env['PATH'] ?? '' } });
      chmodSync(pointerDir, 0o700);
      expect(result.status, result.stderr).toBe(0);
    };
    const declared = (...steps: Array<[string, string]>) => transcript(...steps.flatMap(([call, wi], at) =>
      [request(`p${at}`), declareUse(call, wi), declareResult(call, `p${at}`, wi)]));
    try {
      // Read-only pointer directory: WI, then none; the pointer stays on the WI, the guard follows none.
      run('readonly', () => {
        const seeded = spawnSync(canonicalPython, ['-I', '-c', runner,
          resolve('../ComputeCost'), root, SID, 'seed'], { encoding: 'utf8', env: { PATH: process.env['PATH'] ?? '' } });
        expect(seeded.status, seeded.stderr).toBe(0);
        chmodSync(pointerDir, 0o500);
      });
      expect(sessionCurrentWi(SID, root)).toBe('wi_20261015_422');
      const latestNone = declared(['toolu_1', 'wi_20261015_422'], ['toolu_2', 'none']);
      expect(decide(bash('git push'), undefined, latestNone)?.hookSpecificOutput.permissionDecisionReason).toContain('none');
      // Failed session lock: the pointer stays on the WI, the guard still follows none.
      run('flock');
      expect(sessionCurrentWi(SID, root)).toBe('wi_20261015_422');
      expect(decide(bash('git push'), undefined, latestNone)?.hookSpecificOutput.permissionDecision).toBe('deny');
      // Months out of order: the older December WI record lands last and leaves none as the pointer;
      // the transcript's latest main declaration decides either way.
      run('months');
      expect(sessionCurrentWi(SID, root)).toBe('none');
      expect(decide(bash('git push'), undefined, declared(['toolu_2', 'none'], ['toolu_3', 'wi_20261015_422']))).toBeUndefined();
      expect(decide(bash('git push'), undefined, latestNone)?.hookSpecificOutput.permissionDecision).toBe('deny');
    } finally {
      chmodSync(pointerDir, 0o700);
      rmSync(root, { recursive: true, force: true });
    }
  }, 20000);

  it('runs as a CC hook command', () => {
    const run = (input: object) => execFileSync(process.execPath, [GUARD], { input: JSON.stringify(input), encoding: 'utf8',
      env: { HOME, PATH: process.env['PATH'] ?? '' } });
    const fresh = randomUUID();
    const path = join(PROJECT, `${fresh}.jsonl`);
    writeFileSync(path, transcript(request('p1')));
    // A session that never declared is denied; once its transcript holds a WI declaration it writes.
    expect(JSON.parse(run({ session_id: fresh, transcript_path: path, ...bash('git push') })).hookSpecificOutput.permissionDecision)
      .toBe('deny');
    expect(run({ session_id: fresh, transcript_path: path, ...bash('git status') })).toBe('');
    writeFileSync(path, transcript(request('p1'), declareUse('u1'), declareResult('u1', 'p1')));
    expect(run({ session_id: fresh, transcript_path: path, ...bash('git push') })).toBe('');
    // No transcript to trust: denied with a retry hint.
    expect(JSON.parse(run({ session_id: 'cc-session', ...bash('git push') })).hookSpecificOutput.permissionDecisionReason)
      .toContain('稍后重试');
  });
});

describe('reminder and settings helpers', () => {
  it('appends the reminder to text and block prompts but not to slash commands', () => {
    expect(withSessionWiReminder({ type: 'human', content: 'hi' }).content).toBe(`hi\n\n${SESSION_WI_REMINDER}`);
    expect(withSessionWiReminder({ type: 'human', content: [{ type: 'text', text: 'hi' }] }).content)
      .toEqual([{ type: 'text', text: 'hi' }, { type: 'text', text: SESSION_WI_REMINDER }]);
    expect(withSessionWiReminder({ type: 'human', content: '/compact' }).content).toBe('/compact');
  });

  it('names the session\'s latest WI in a human request\'s reminder', () => {
    expect(withSessionWiReminder({ type: 'human', content: 'hi' }, 'wi_20261129_941').content)
      .toBe('hi\n\n[Relay] 本请求尚未声明归属（本会话最近归属 wi_20261129_941；同一工作就再声明它）。');
  });

  it('adds no reminder to a delivery Relay marked as naming its WI; a human pasting the whole card still gets one', () => {
    const card = '[Host session continuation：换会话接续，不是新的人类决定。]\n[Host continuation operation: op_1]\n'
      + '接续 wi_20261129_941。\n不新建 WI。\n先声明本请求属于 WI wi_20261129_941。';
    const hinted = '[Host 上下文提醒，不是人类决定：本会话已压缩 3 次。]\n\n' + card;
    for (const content of [card, hinted, [{ type: 'text', text: card }]]) {
      const message = namingRequestWi({ type: 'human', content }, 'wi_20261129_941');
      expect(message[NAMED_REQUEST_WI]).toBe('wi_20261129_941');
      expect(withSessionWiReminder(message, 'wi_20261129_941')).toBe(message);
    }
    // The same text without the mark is a human request: the text is never parsed.
    expect(withSessionWiReminder({ type: 'human', content: card }).content).toBe(`${card}\n\n${SESSION_WI_REMINDER}`);
    expect(withSessionWiReminder({ type: 'human', content: hinted }, 'wi_20261129_941').content)
      .toBe(`${hinted}\n\n[Relay] 本请求尚未声明归属（本会话最近归属 wi_20261129_941；同一工作就再声明它）。`);
    // A mark that is no WI marks nothing.
    expect(namingRequestWi({ type: 'human', content: 'x' }, 'none')).toEqual({ type: 'human', content: 'x' });
  });

  it('merges the hook into the single CC --settings value', () => {
    const inline = ['-p', '--settings', JSON.stringify({ apiKeyHelper: '', hooks: { Stop: [{ hooks: [] }] } })];
    addCcHostHookSettings(inline, { guard: true }, '/node');
    const settings = JSON.parse(inline[2]);
    expect(inline.filter(arg => arg === '--settings')).toHaveLength(1);
    expect(settings.apiKeyHelper).toBe('');
    expect(settings.hooks.Stop).toHaveLength(1);
    expect(settings.hooks.PreToolUse[0].matcher).toBe(GUARD_MATCHER);
    expect(settings.hooks.PreToolUse[0].hooks[0].command).toBe(`'/node' '${GUARD}'`);
    expect(settings.hooks.PostToolUse).toBeUndefined();
    expect(settings.hooks.PostToolUseFailure).toBeUndefined();
    const none = ['-p'];
    addCcHostHookSettings(none, { guard: true }, '/node');
    expect(JSON.parse(none[2]).hooks.PreToolUse).toHaveLength(1);
  });

  it('registers the WI evidence hook with or without the guard, and nothing when neither applies', () => {
    const evidence = "'/py' '/cc/runtime/cc-wi-evidence-hook.py'";
    const unguarded = ['-p'];
    addCcHostHookSettings(unguarded, { guard: false, evidence }, '/node');
    const group = [{ matcher: EVIDENCE_MATCHER, hooks: [{ type: 'command', command: evidence, timeout: 10 }] }];
    expect(JSON.parse(unguarded[2]).hooks).toEqual({ PostToolUse: group, PostToolUseFailure: group });
    const guarded = ['-p'];
    addCcHostHookSettings(guarded, { guard: true, evidence }, '/node');
    expect(Object.keys(JSON.parse(guarded[2]).hooks)).toEqual(['PreToolUse', 'PostToolUse', 'PostToolUseFailure']);
    const bare = ['-p'];
    addCcHostHookSettings(bare, {}, '/node');
    expect(bare).toEqual(['-p']);
  });

  it('counts only a completed successful Codex declaration', () => {
    const row = (status: string, isError: boolean) => JSON.stringify({ type: 'event_msg', payload: { type: 'item_completed',
      item: { type: 'McpToolCall', server: 'pulse-request-purpose', tool: 'declare_session_wi', status, result: { isError } } } });
    expect(codexSessionDeclared(row('completed', false) + '\n')).toBe(true);
    expect(codexSessionDeclared(row('completed', true) + '\n')).toBe(false);
    expect(codexSessionDeclared(row('failed', false) + '\n')).toBe(false);
    expect(codexSessionDeclared(undefined)).toBe(false);
  });
});
