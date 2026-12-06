/** The persisted pool key is a compatibility format, not a caller-owned protocol. */
export interface ConversationAddress {
  userId: string;
  agentId: string;
  channelScope?: 'feishu';
}

export function formatConversationPoolKey(address: ConversationAddress): string {
  if (!address.userId || !address.agentId)
    throw new TypeError('Invalid conversation address');
  // Formatting preserves configured legacy identifiers. Parsing an ambiguous
  // persisted key still fails closed; it must not make Router construction fail.
  const base = `${address.userId}:${address.agentId}`;
  return address.channelScope === 'feishu' ? `${base}:feishu` : base;
}

export function parseConversationPoolKey(poolKey: string): ConversationAddress | undefined {
  const segments = poolKey.split(':');
  if ((segments.length !== 2 && segments.length !== 3)
    || !segments[0] || !segments[1]
    || (segments.length === 3 && segments[2] !== 'feishu')) return undefined;
  return segments.length === 3
    ? { userId: segments[0], agentId: segments[1], channelScope: 'feishu' }
    : { userId: segments[0], agentId: segments[1] };
}

/** Only the channel credentials decide which conversation an address names. */
interface ChannelCredentials {
  botToken?: string;
}

/**
 * The channel whose conversation this address names for the configured Agent.
 * A Feishu-only Agent (no Telegram bot) keeps its Feishu conversation under
 * the unscoped key; the `:feishu` suffix exists only beside a Telegram bot.
 */
export function conversationAddressChannel(address: ConversationAddress, agent: ChannelCredentials): 'feishu' | 'telegram' {
  return address.channelScope === 'feishu' || (!address.channelScope && !agent.botToken) ? 'feishu' : 'telegram';
}

/**
 * Whether the current configuration still routes this address. A `:feishu`
 * key outlives the Telegram bot that made it necessary; once the Agent is
 * Feishu-only, Feishu uses the unscoped key and the suffixed record has no consumer.
 */
export function conversationAddressInUse(address: ConversationAddress, agent: ChannelCredentials): boolean {
  return address.channelScope !== 'feishu' || !!agent.botToken;
}

/** One launch's claim on a conversation's entry; compared by identity, never by value. */
export interface ConversationEntryHold { readonly entry: 'feishu' | 'telegram' | undefined }

/**
 * The channel each conversation was launched for, as conversationLaunch resolved it from the
 * Agent's channel credentials. A pool key alone cannot say: a Feishu-only Agent's Feishu
 * conversation has the unscoped key a Telegram conversation has.
 *
 * Each launch holds its own record. `launching` is the latest launch still starting (the proofs
 * its runtime writes while starting carry its channel); `running` is the run that started. A
 * launch or run changes the records only while it still holds them, so a cancelled, failed or late
 * cleanup never overwrites a successor's entry.
 */
const launching = new Map<string, ConversationEntryHold>();
const running = new Map<string, ConversationEntryHold>();

/** The runtime manager, before every spawn: this launch's channel stands while it starts. */
export function beginConversationEntry(poolKey: string, entry: 'feishu' | 'telegram' | undefined): ConversationEntryHold {
  const hold: ConversationEntryHold = { entry };
  launching.set(poolKey, hold);
  return hold;
}

/**
 * The launch's runtime started: it becomes the conversation's run, unless a later launch has
 * already taken over (then that launch decides). Returns whether it did.
 */
export function startConversationEntry(poolKey: string, hold: ConversationEntryHold): boolean {
  if (launching.get(poolKey) !== hold) return false;
  launching.delete(poolKey);
  running.set(poolKey, hold);
  return true;
}

/** The launch failed or was cancelled: if it still holds the record, the run before it (if any) stands again. */
export function failConversationEntry(poolKey: string, hold: ConversationEntryHold): void {
  if (launching.get(poolKey) === hold) launching.delete(poolKey);
}

/** The run ended (killed or reclaimed): its entry goes, if it is still the conversation's run. */
export function endConversationEntry(poolKey: string, hold: ConversationEntryHold | undefined): void {
  if (hold && running.get(poolKey) === hold) running.delete(poolKey);
}

/** Every run ended (all killed). */
export function forgetConversationEntries(): void {
  launching.clear();
  running.clear();
}

/**
 * The entry Relay records in a conversation's native source proof (`feishu` or `telegram`), which
 * the kernel reports as the session's entry. A `:feishu` key is Feishu; an unscoped key is the
 * channel it was launched for, else Telegram (the unscoped key of an Agent with a Telegram bot);
 * anything that is no conversation key is `relay`.
 */
export function conversationEntry(poolKey: string): 'feishu' | 'telegram' | 'relay' {
  const address = parseConversationPoolKey(poolKey);
  if (!address) return 'relay';
  if (address.channelScope === 'feishu') return 'feishu';
  const hold = launching.get(poolKey) ?? running.get(poolKey);
  return hold?.entry ?? 'telegram';
}
