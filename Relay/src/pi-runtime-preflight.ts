import {readFileSync} from 'node:fs';
import {createRouter} from './router.js';
import {conversationAddressChannel, conversationAddressInUse, parseConversationPoolKey} from './conversation-address.js';
import {channelConversationAgent} from './channel-conversation.js';
import {conversationLaunch} from './conversation-launch.js';
import {buildPiCommand, type PiRuntimeManifest} from './pi-runtime-config.js';
import type {PersistedSession, PersistedState} from './types.js';

/** Work this record still owes: a WI binding, an entry, rollover or switch in
 * flight, or a turn the user is waiting on. Historical bindings owe nothing. */
function hasUnsettledWork(session: PersistedSession): boolean {
  return !!session.activeWorkItemRuntimeBinding || !!session.pendingWorkItemEntry
    || !!session.pendingNativeRollover || !!session.pendingWiSwitch
    || (session.pendingMaintenanceTurns?.length ?? 0) > 0
    || !!session.wasBusyAtShutdown || !!session.interruptedUserMessage;
}

/** Build the same retained launch as channel intake before stopping the old
 * Relay. No child, model request, message, state update or lifecycle operation.
 * Profile roots come from reviewed Host deployment, never from session state. */
export function verifyRetainedPiConversations(configPath: string, statePath: string,
  manifest: PiRuntimeManifest, environment: NodeJS.ProcessEnv): {verified: number} {
  const router = createRouter(configPath);
  const state = JSON.parse(readFileSync(statePath, 'utf8')) as PersistedState;
  let verified = 0;
  for (const [poolKey, session] of Object.entries(state.sessions)) {
    if (session.runtime !== 'pi' || !session.sessionId) continue;
    const address = parseConversationPoolKey(poolKey);
    if (!address) throw new Error('Retained Pi conversation address is invalid');
    const configured = router.getAgents(address.userId).find(agent => agent.id === address.agentId);
    if (!configured) continue; // Retired bot configuration has no current consumer.
    // A `:feishu` key the Agent no longer routes is history unless it still owes work.
    if (!conversationAddressInUse(address, configured) && !hasUnsettledWork(session)) continue;
    // Same channel resolution as intake: a Feishu-only Agent's unscoped key is its Feishu conversation.
    const channel = conversationAddressChannel(address, configured);
    const agent = channelConversationAgent(configured, channel === 'feishu' ? 'feishu' : 'tg');
    const profileId = agent.conversationRuntime?.isolationProfile;
    if (!profileId || !manifest.profiles[profileId]?.workItemCoreHost) continue;
    const config = conversationLaunch({poolKey, agent, session, channel, intent: 'inbound'});
    const spec = buildPiCommand(config, manifest, environment);
    const hasHistory = session.turnCount > 0 || !!session.activeWorkItemRuntimeBinding
      || !!session.terminalWorkItemRuntimeBinding;
    if (hasHistory && !spec.args.includes('--session')) {
      throw new Error('Retained Pi conversation transcript is unavailable; deployment cannot replace it');
    }
    verified++;
  }
  return {verified};
}
