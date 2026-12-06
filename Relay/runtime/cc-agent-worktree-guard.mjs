/**
 * CC PreToolUse hook on the Agent tool: refuses `isolation: "worktree"`.
 *
 * CC 2.1.328 always offers that parameter in the Agent tool's schema and
 * description, and no permission rule reaches it (an `Agent(...)` rule matches
 * the agent type only), so the refusal happens when the call is made. A worktree
 * would be created in the shared repository, which the sandbox forbids.
 * Every other Agent call passes untouched.
 */
import { fileURLToPath } from 'node:url';

export const WORKTREE_DENIAL = 'Relay 上不能用 isolation: "worktree"：它会在共享仓库里建 worktree，沙箱禁止。'
  + '去掉 isolation 重新派发；需要独立工作区时，用 pulse_work_item 的 allocate_workspaces 申请。';

/** Hook decision for one PreToolUse input; undefined lets the call proceed. */
export function preToolUseDecision(input) {
  if (input?.tool_input?.isolation !== 'worktree') return undefined;
  return { hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny',
    permissionDecisionReason: WORKTREE_DENIAL } };
}

async function main() {
  let raw = '';
  for await (const chunk of process.stdin) raw += chunk;
  let input;
  try { input = JSON.parse(raw); } catch { return; }
  const decision = preToolUseDecision(input);
  if (decision) process.stdout.write(JSON.stringify(decision));
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) await main();
