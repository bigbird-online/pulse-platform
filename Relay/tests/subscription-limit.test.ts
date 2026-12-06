import { describe, expect, it } from 'vitest';
import { leadingSubscriptionLimit, subscriptionLimitMatch } from '../src/subscription-limit.js';
import { publicRuntimeErrorDetail } from '../src/public-runtime-failure.js';

// Verbatim from the 2026-11-28 04:42 hypnos run (amanda-space session 3724a41b).
const FIVE_HOUR = "You've hit your 5-hour limit · resets 5:40am (Asia/Taipei)";

describe('subscription limit recognition', () => {
  it('takes every window CC and Codex name', () => {
    for (const text of [
      FIVE_HOUR,
      "You've hit your session limit · resets 5:20pm (Asia/Taipei)",
      "You've hit your weekly limit · resets Nov 16, 2pm (Asia/Taipei)",
      "You've hit your Opus limit · resets 6pm (UTC)",
      "You've hit your daily limit",
      "You've hit your limit · resets 3am (Asia/Taipei)",
      "You've hit your usage limit. Upgrade to Pro",
      'Claude usage limit reached|1764000000',
    ]) expect(subscriptionLimitMatch(text), text).toBeDefined();
    expect(subscriptionLimitMatch(FIVE_HOUR)).toBe('hit your 5-hour limit');
  });

  it('does not stretch across lines or far-apart words', () => {
    expect(subscriptionLimitMatch("you've hit your\nlimit")).toBeUndefined();
    expect(subscriptionLimitMatch(`You've hit your ${'x'.repeat(60)} limit`)).toBeUndefined();
    expect(subscriptionLimitMatch('rate limit exceeded')).toBeUndefined();
  });

  it('does not take a model\'s prose about limits for a notice', () => {
    expect(subscriptionLimitMatch('When you hit your rate limit, the job waits.')).toBeUndefined();
    expect(subscriptionLimitMatch('If a run hit your daily limit, retry later')).toBeUndefined();
  });

  it('takes a notice line after diagnostics, never a reply quoting the sentence', () => {
    expect(subscriptionLimitMatch(`cc exited with code 1\nAPI retry (429)\n${FIVE_HOUR}\n`)).toBe('hit your 5-hour limit');
    expect(subscriptionLimitMatch(`The dashboard copy reads: ${FIVE_HOUR}. The update is complete.`)).toBeUndefined();
    for (const separator of ['\r', '\v', '\f', '\u0085', '\u2028', '\u2029']) {
      expect(subscriptionLimitMatch(`You've hit your 5-hour${separator}limit`), JSON.stringify(separator)).toBeUndefined();
    }
    expect(subscriptionLimitMatch("You've hit your limit of three retries and stopped")).toBeUndefined();
  });

  it('treats only an opening phrase as a notice', () => {
    expect(leadingSubscriptionLimit(`  ${FIVE_HOUR}`)).toBe("You've hit your 5-hour limit");
    expect(leadingSubscriptionLimit(`The log said: ${FIVE_HOUR}`)).toBeUndefined();
  });

  it('words the public failure of every Claude window the same way, and Codex usage apart', () => {
    expect(publicRuntimeErrorDetail(FIVE_HOUR)).toContain('Claude 订阅用量已达上限');
    expect(publicRuntimeErrorDetail("You've hit your usage limit · resets 6:00pm (Asia/Taipei)")).toContain('模型订阅用量已达上限');
  });
});
