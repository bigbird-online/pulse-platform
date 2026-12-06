/** Types of runtime/cc-agent-worktree-guard.mjs for the TypeScript sources that import it. */
export declare const WORKTREE_DENIAL: string;
export interface PreToolUseDenial {
  hookSpecificOutput: { hookEventName: 'PreToolUse'; permissionDecision: 'deny'; permissionDecisionReason: string };
}
export declare function preToolUseDecision(input: unknown): PreToolUseDenial | undefined;
