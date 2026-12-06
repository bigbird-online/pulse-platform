/** Internal send settlement: ownership moved, without claiming model execution. */
export class TurnCustodyTransferred extends Error {
  constructor(readonly owner: 'durable-pending' | 'fallback-runtime') {
    super(`Turn retained by ${owner}`);
    this.name = 'TurnCustodyTransferred';
  }
}

/** A fallback caller already owns the queued payloads and their attachments. */
export interface RuntimeKillOptions { queueDisposition?: 'retain' | 'transfer' }

export interface CustodyTurn {
  seq: number;
  queuedAt: number;
  message: import('./types.js').StreamJsonMessage;
  turn?: import('./types.js').ConversationTurnContext;
}
export type CustodyIntent = 'cancel' | 'resume';
/** A view over actual frozen owners, never an additional executable queue. */
export interface CustodyBatch {
  tenantId: string;
  runtime: import('./types.js').ConversationRuntimeId;
  turns: readonly CustodyTurn[];
  /** The original adapter owner/binding, read without claiming a replacement instance. */
  binding?: { isCurrent(): boolean; sessionId(): string };
  /** An executing/native continuation head resumes its original session, never as raw pending. */
  interruption?: { messageText?: string };
  /** Optional adapter-owned access to the same existing strict state writer. */
  confirm?():void;
  commit(owner: 'durable-pending' | 'fallback-runtime' | 'cancelled'): void;
}
