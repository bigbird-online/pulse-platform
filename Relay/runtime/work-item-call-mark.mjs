/**
 * The machine-readable outcome of one `pulse_work_item` call over CC's MCP
 * bridge (pi-work-item-core.mjs callOutcome). CC hands a PostToolUse hook only
 * the result's content blocks: `_meta` stays out of the hook input and
 * `structuredContent` would replace the text the model reads. So the outcome
 * travels as the last content block, one line `pulse_call: {json}`, which
 * ComputeCost's evidence hook (runtime/cc-wi-evidence-hook.py) reads instead
 * of the brief. Keep CALL_MARK in step with the hook's.
 */
export const CALL_MARK = 'pulse_call: ';
export const FAILED_CALL = Object.freeze({call_status: 'failed', kernel_status: null});

export function marked(answer, call) {
  return {...answer, content: [...(answer.content ?? []), {type: 'text', text: CALL_MARK + JSON.stringify(call)}]};
}
